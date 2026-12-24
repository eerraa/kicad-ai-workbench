"""Per-net physical copper connectivity of a canonical PCB geometry (diagnostic; P5).

Public API (CLI wiring belongs to P10):
  connectivity(geometry, *, fills, zone_fills, nets=None, budgets=Budgets())
      -> P1 result envelope, schema_version kai.pcb-connectivity/1

Inputs, validation, refusals and fill-state pairing are pcb_query's (copper kinds are required).
fills ("saved" | "refilled") selects pad/via flashing and, with zone_fills=True, zone fills; with
zone_fills=False zone fills are left out on purpose (the result says so). nets (None = every net of the
geometry, the no-net "" included) limits the nets analysed; unknown nets are refused.

Physical components come first, pad membership after: every piece of copper is one node on one layer -
a track's stroke (arcs inscribed within the tolerance), each polygon of a zone fill, of a copper graphic
(copper of its net), of a pad's or a via's copper on one layer. non_copper_pads are never copper. Two
same-net pieces on one layer are joined when their distance is at most twice the recorded extraction
tolerance (each side's tessellation lies within the tolerance of the true shape); separate polygons of one
pad join only that way. Layers are joined only through physical plating: the barrel (the drill shape) of a
via on every layer of its actual span, of a plated through-hole pad on every layer it declares, is one node
with a piece on each of those layers, present whether or not the ring is flashed there; it joins only the
pieces it reaches on each layer. Copper on several layers without plating (SMD pads on both sides, NPTH
pads with copper) joins nothing: such pads are listed as non_plated_multilayer. A pad whose copper is
physically split is a member of every component holding one of its pieces.

Per net: components (pads with the layers of their pieces in the component, tracks, vias, zone fill
polygons and copper graphic polygons, plated transitions = barrels in the component, layers, island = no
pad, holes = interior rings of the component's merged copper per layer), pads_without_copper,
non_plated_multilayer, and the track ends:
  dangling   an end whose round cap reaches no other copper of the net on its layer;
  off_centre an end reaching a pad or via away from its anchor (more than the tolerance), or reaching a
             track whose centreline it does not meet;
  t_joint    an end on another track's centreline (within the tolerance) away from that track's ends.
Spatial joins are charged to budgets.max_pairs and the wall clock is checked between GEOS operations.
"""
from __future__ import annotations

from collections import defaultdict
import math

import shapely
from shapely.geometry import Point
from shapely.strtree import STRtree

from .pcb_contract import ContractError
from .pcb_diff import _arc
from .pcb_query import (COPPER_KINDS, FILL_STATES, Budgets, check_budgets, drill_shape, execute, known, load,
                        names, polygons, resolve, stroke)


VERSION = "kai.pcb-connectivity/1"


def point_track_distance(p, track):
    """Exact distance from a point to a track's centreline (segment or true arc)."""
    (sx, sy), (ex, ey) = track["start"], track["end"]
    if track["kind"] == "segment":
        dx, dy = ex - sx, ey - sy
        t = max(0.0, min(1.0, ((p[0] - sx) * dx + (p[1] - sy) * dy) / (dx * dx + dy * dy)))
        return math.hypot(p[0] - sx - t * dx, p[1] - sy - t * dy)
    (cx, cy), r, sweep = _arc(track)
    start = math.atan2(sy - cy, sx - cx)
    t = (math.atan2(p[1] - cy, p[0] - cx) - start) % math.tau
    if (t <= sweep) if sweep > 0 else ((-t) % math.tau <= -sweep):
        return abs(math.hypot(p[0] - cx, p[1] - cy) - r)
    return min(math.dist(p, track["start"]), math.dist(p, track["end"]))


class _Find:
    def __init__(self):
        self.parent = {}

    def root(self, key):
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def join(self, a, b):
        ra, rb = self.root(a), self.root(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _pieces(sides, nets, tolerance, budgets, zone_fills):
    """[(node, kind, item, layer, shapely geometry, polygon index, is barrel)] of the copper of `nets`: one piece
    per polygon; a plated barrel is one node with a piece on every layer of its span."""
    out = []
    for kind in COPPER_KINDS:
        for uid, (item, selected) in sorted(sides[kind].items()):
            if item["net"] not in nets:
                continue
            if kind == "tracks":
                out.append((("tracks", uid), kind, item, item["layer"], stroke(item, tolerance, budgets), None,
                            False))
            elif kind == "copper_graphics":
                for i, poly in enumerate(polygons(item["polygons"])):
                    out.append((("copper_graphics", uid, i), kind, item, item["layer"], poly, i, False))
            elif kind == "zones":
                if item["rule_area"] or not zone_fills:
                    continue
                for layer in item["layers"]:
                    for i, poly in enumerate(polygons(selected.get(layer, []))):
                        out.append((("zones", uid, layer, i), kind, item, layer, poly, i, False))
            else:
                barrel = None
                if kind == "vias":
                    barrel = drill_shape({"pos": item["pos"], "size": [item["drill"]] * 2, "rotation": 0}, tolerance)
                elif item["plated"]:
                    barrel = drill_shape(item["drill"], tolerance)
                for layer in item["layers"]:
                    for i, poly in enumerate(polygons(selected.get(layer, []))):
                        out.append(((kind, uid, layer, i), kind, item, layer, poly, i, False))
                    if barrel is not None:
                        out.append(((kind, uid, "barrel"), kind, item, layer, barrel, None, True))
    return out


def _end(track, end, **extra):
    return {"track": track["id"], "end": end, "layer": track["layer"], "pos": track[end], **extra}


def _analyse(pieces, tolerance, clock, refs_of, order):
    join = 2 * tolerance
    find = _Find()
    for node, *_ in pieces:
        find.root(node)
    trees = {}
    for layer in order:
        idx = [i for i, p in enumerate(pieces) if p[3] == layer]
        if not idx:
            continue
        geoms = [pieces[i][4] for i in idx]
        tree = STRtree(geoms)
        trees[layer] = (tree, idx)
        # One query per piece: each result holds at most len(geoms) pairs and is charged before it is used,
        # so no more than max_pairs + len(geoms) pairs ever exist (a bulk query could hold n^2 at once).
        for a, geom in enumerate(geoms):
            near = tree.query(geom, predicate="dwithin", distance=join)
            clock.charge_pairs(len(near))
            for b in near.tolist():
                if a < b:
                    find.join(pieces[idx[a]][0], pieces[idx[b]][0])
    ends = {"dangling": [], "off_centre": [], "t_joints": []}
    for i, (node, kind, item, layer, *_) in enumerate(pieces):
        if kind != "tracks":
            continue
        tree, idx = trees[layer]
        for end in ("start", "end"):
            p = item[end]
            hits = [idx[j] for j in tree.query(Point(p), predicate="dwithin",
                                               distance=item["width"] / 2 + join).tolist() if idx[j] != i]
            clock.charge_pairs(len(hits) + 1)
            if not hits:
                ends["dangling"].append(_end(item, end))
            seen = set()  # a pad or via reached through several of its pieces is judged once
            for j in sorted(hits, key=lambda j: pieces[j][0]):
                other_kind, other = pieces[j][1], pieces[j][2]
                if (other_kind, other["id"]) in seen:
                    continue
                seen.add((other_kind, other["id"]))
                to = {"kind": other_kind, "id": other["id"]}
                if other_kind in ("pads", "vias"):
                    offset = math.dist(p, other["pos"])
                    if offset > tolerance:
                        ends["off_centre"].append(_end(item, end, to=to, offset_mm=offset))
                elif other_kind == "tracks":
                    if min(math.dist(p, other["start"]), math.dist(p, other["end"])) <= tolerance:
                        continue
                    offset = point_track_distance(p, other)
                    if offset <= tolerance:
                        ends["t_joints"].append(_end(item, end, on=other["id"]))
                    else:
                        ends["off_centre"].append(_end(item, end, to=to, offset_mm=offset))
    groups = defaultdict(list)
    for i, piece in enumerate(pieces):
        groups[find.root(piece[0])].append(i)
    components = []
    for members in groups.values():
        clock.check()
        pads, layers, items, transitions = {}, set(), defaultdict(set), {}
        for i in members:
            node, kind, item, layer, _, poly, barrel = pieces[i]
            layers.add(layer)
            if kind == "pads":
                entry = pads.setdefault(item["id"], {"id": item["id"], "ref": refs_of.get(item["footprint"].lower()),
                                                     "number": item["number"], "layers": set()})
                entry["layers"].add(layer)
            elif kind in ("zones", "copper_graphics"):
                items[kind].add((item["id"], layer, poly))
            else:
                items[kind].add(item["id"])
            if barrel:
                transitions.setdefault((kind, item["id"]), set()).add(layer)
        holes = {}
        for layer in order:
            merged = shapely.union_all([pieces[i][4] for i in members if pieces[i][3] == layer])
            count = sum(len(p.interiors) for p in getattr(merged, "geoms", [merged]) if p.geom_type == "Polygon")
            if count:
                holes[layer] = count
        pad_list = sorted(({**e, "layers": [l for l in order if l in e["layers"]]} for e in pads.values()),
                          key=lambda e: (e["ref"] or "", e["number"], e["id"]))
        components.append({
            "layers": [l for l in order if l in layers], "pads": pad_list, "island": not pad_list,
            "tracks": sorted(items["tracks"]), "vias": sorted(items["vias"]),
            "zones": [{"id": z, "layer": l, "polygon": p} for z, l, p in sorted(items["zones"])],
            "copper_graphics": [{"id": c, "layer": l, "polygon": p} for c, l, p in sorted(items["copper_graphics"])],
            "transitions": [{"kind": k, "id": u, "layers": [l for l in order if l in ls]}
                            for (k, u), ls in sorted(transitions.items())],
            "holes": holes, "_nodes": {pieces[i][0] for i in members}})
    components.sort(key=lambda c: (c["island"], [(p["ref"] or "", p["number"], p["id"]) for p in c["pads"]],
                                   sorted(map(str, c["_nodes"]))))
    for index, c in enumerate(components):
        c["index"] = index
    return components, ends


def connectivity(geometry, *, fills, zone_fills, nets=None, budgets=Budgets()) -> dict:
    """Components and joint diagnostics per net (module docstring); diagnostic only."""
    if fills not in FILL_STATES:
        raise ContractError("/parameters/fills", "expected 'saved' or 'refilled'")
    if not isinstance(zone_fills, bool):
        raise ContractError("/parameters/zone_fills", "expected true or false")
    nets = names(nets, "nets", empty=True)
    parameters = {"fills": fills, "zone_fills": zone_fills, "nets": nets, "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        g = load(geometry, "geometry", COPPER_KINDS, hashes, budgets)
        known(nets, g["nets"], "nets")
        tolerance, order = g["provenance"]["tolerance"], g["layers"]
        sides = resolve(g, fills, "geometry")
        refs_of = {fp["id"].lower(): fp["ref"] for fp in g["footprints"]}
        if not zone_fills:
            warnings.append("zone fills excluded on request (zone_fills=false): zone copper joins nothing")
        result = {}
        for net in (nets if nets is not None else sorted(g["nets"])):
            clock.check()
            pieces = _pieces(sides, {net}, tolerance, budgets, zone_fills)
            components, ends = _analyse(pieces, tolerance, clock, refs_of, order)
            node_component = {n: c["index"] for c in components for n in c.pop("_nodes")}
            pads = [item for item, _ in sides["pads"].values() if item["net"] == net]
            pad_nodes = defaultdict(set)
            for node, kind, item, *_ in pieces:
                if kind == "pads":
                    pad_nodes[item["id"].lower()].add(node)
            multilayer = []
            for item in sorted(pads, key=lambda i: i["id"]):
                if not item["plated"] and len(item["layers"]) > 1:
                    multilayer.append({
                        "id": item["id"], "ref": refs_of.get(item["footprint"].lower()), "number": item["number"],
                        "pad_kind": item["kind"], "layers": item["layers"],
                        "components": sorted({node_component[n] for n in pad_nodes.get(item["id"].lower(), ())})})
            result[net] = {
                "components": components,
                "pad_components": sum(1 for c in components if not c["island"]),
                "islands": sum(1 for c in components if c["island"]),
                "pads_without_copper": sorted(i["id"] for i in pads if i["id"].lower() not in pad_nodes),
                "non_plated_multilayer": multilayer, **ends}
        return {"tolerance": tolerance, "join_distance_mm": 2 * tolerance, "fills": fills, "zone_fills": zone_fills,
                "nets": result,
                "summary": {"nets": len(result),
                            "split_nets": sorted(n for n, r in result.items() if r["pad_components"] > 1),
                            "nets_with_islands": sorted(n for n, r in result.items() if r["islands"]),
                            **{k: sum(len(r[k]) for r in result.values())
                               for k in ("dangling", "off_centre", "t_joints", "non_plated_multilayer")}}}
    return execute(VERSION, __file__, parameters, budgets, compute)
