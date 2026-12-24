"""Sensitive-copper diagnostics: proximity of changed copper, layer crossings and reference rails (P6).

Public API (CLI wiring belongs to P10; the router's acceptance gate may call the same functions):
  proximity(base, new, groups, *, base_fills, new_fills, budgets=Budgets())       -> kai.pcb-proximity/1
  crossings(geometry, spec, *, grouping=None, budgets=Budgets())                  -> kai.pcb-crossings/1
  group_crossings(events, policy, *, budgets=Budgets())                           -> grouped passes (pure)
  rails(geometry, crossings_result, spec, *, budgets=Budgets())                    -> kai.pcb-rails/1
  overlaps(geometry, spec, *, fills, base=None, base_fills=None, budgets=Budgets()) -> kai.pcb-overlaps/1
Each returns a P1 result envelope (except group_crossings, which crossings also uses). Geometry inputs,
validation and refusals are pcb_query's; base/new as pcb_diff.diff takes them (a refused diff refuses
proximity with the diff's completeness). Specs are dicts or JSON paths (JSON only: no text parsing, no
code execution); every field is required, unknown fields and unknown nets/layers are refused. Lengths
are in mm; the tolerance is the input's recorded extraction tolerance. Nothing here is a gate.

proximity: groups = {"groups": [{"name", "nets": [...], "layers": [...], "exposure_mm"}]}. The changed
copper is P4's selection (pcb_diff.changed_copper): added, modified in place and fill-only copper, each
in its new state. For every changed item off the group's nets and every group layer on which both have
copper (new fill state): gap_mm = edge-to-edge distance to the group's copper (0 when touching), and for
tracks exposure_mm = centreline length whose copper edge is within the group's exposure_mm of it.

crossings: spec = {"groups": [{"name", "nets"}], "layers": [...], "exclude_nets": [...]}. A raw event is
a pair of tracks on two different spec layers, the sensitive one on a group net, the aggressor on any
other net that is neither in the group nor excluded: both layer directions are always searched. Two
methods, reported separately per event:
  centreline   intersection points of the two centrelines (arcs inscribed within the tolerance);
  overlap      plan-view overlap of the two copper strokes with positive area (touching is no overlap),
               one site per overlap piece at the aggressor centreline point nearest the piece.
Each site carries the actual acute crossing angle between the two tangents there (0..90 degrees).
data.geometry_sha256 (pcb_query.content_hash) names the geometry state the events belong to.
Grouping/counting is only done for a separately declared policy (never a default):
  {"method": "overlap" | "centreline", "directions": [[sensitive_layer, aggressor_layer], ...],
   "scope": "aggressor_track", "distance_mm", "metric": "chebyshev" | "euclidean",
   "quantum_mm": null | q}
Per group and aggressor track, sites of the method and directions (in sensitive-track UUID, then
position order; positions first rounded to q when q is given) merge greedily into the first pass whose
representative is closer than distance_mm (strictly); every other site starts a pass. Sites are the actual
crossing sites above, and a policy's counts are those of its own declaration, nothing more. Every
comparison is charged to budgets.max_pairs before it is made.

rails: crossings_result is a successful kai.pcb-crossings/1 result of this very geometry state: its
data.geometry_sha256 (pcb_query.content_hash over the copper, both fill states and the provenance - board,
project and rules hashes, tolerance, fill mode, simulated removals) must equal this geometry's, as must the
board hash and tolerance, and every event's sensitive and aggressor reference (id, net, layer, kind,
width) must be this geometry's track; any mismatch is refused. spec = {"fills", "method", "layers",
"reference_nets", "pairs", "pair_probe_mm", "pair_distance_mm", "sample_spacing_mm", "window_mm",
"gap_mm", "min_width_mm", "search_mm"} with search_mm >= gap_mm + min_width_mm and tolerance <=
sample_spacing_mm <= 2 * window_mm (finer is below the geometry's resolution; coarser can leave a window
without a sample). For every site of the method whose sensitive layer is listed, the members of the line
are judged: the sensitive net (anchor: the point of the event's sensitive track nearest the site) and, when
that net is in a declared pair, its partner if a partner track on the layer passes within pair_probe_mm +
pair_distance_mm of that anchor (anchor: the partner centreline point nearest it; "coupled") - so both
exterior sides of a pair are judged even where the aggressor crosses one member only. A member's tracks on
the layer are sampled every sample_spacing_mm from each track start (arcs along the arc), and the samples
within window_mm of the member's anchor are used; their count is charged to budgets.max_pairs before any
is generated. At each sample a ray leaves the track edge along each normal ("+" is the normal (-dy, dx) of
the event's sensitive track direction (dx, dy), the right-hand side on screen with y down, for both
members; samples of tracks drawn the other way are turned to match) for search_mm through the reference
nets' copper on that layer in the spec's fill state. The rail at a sample is the contiguous copper interval
on the ray that starts nearest the edge: gap = its start, width = its length (a lower bound when it
reaches the ray end); it is present when the gap is at most gap_mm. A side facing the other member (its
centreline within pair_distance_mm of the point pair_probe_mm out along that normal) is inner and not
judged. Per member and side: status rail (present at every judged sample) | partial | none | inner |
no_samples; present_at_every_sample (sampled presence only - not physical continuity or connection, which
a caller checks on the rail copper's identities with P5 connectivity); min/max gap; min width (and whether
it is a lower bound); meets_min_width; and the rail copper's identity (kind, UUID, layer, zone/graphic
polygon, as P5 lists them). exterior_ok: every member has samples and a side that is not inner, and every
such side is a rail meeting min_width_mm.

overlaps: spec = {"groups": [{"name", "nets", "reference_nets"}], "layers": [...]} (at least two layers; a
group's reference nets are not its nets). Copper is every copper kind in plan view: pads, tracks and arcs,
vias, zone fills and copper graphics, pad/via copper as flashed and zones as filled in the selected fill
state (rule areas have none). For a group and a spec layer L, the projection onto L is the union of the
group nets' copper on the other spec layers; the overlap of a net on L, for every net that is neither a group
net nor a reference net (the no-net "" included), is that net's copper on L intersected with the projection.
Both layer directions follow from taking every L. A region is a connected piece of an overlap with positive
area (touching is no overlap): its area, a point inside it (pos), its bounds, its contributing items
{"net": the net's items on L, "group": the group's items on the other layers}, each an item whose copper
meets the region with positive area, as {"kind", "id", "net", "layer", "polygon"} (polygon: the zone fill or
graphic polygon index, else null), and, report only, the sites of the track pairs among them inside it
(sensitive group track, aggressor net track, pos, area_mm2 and angle_deg as crossings' overlap method gives
them). With base (the same board in another state, base_fills its fill state; equal tolerance, KiCad version
and board frame are required, as pcb_diff requires) the overlaps O_base are computed on base too, and per
group, net and layer the growth is G = O - buffer(O_base, tolerance): the overlap here less every point within
the input's extraction tolerance of the base's overlap (shapely's default buffer, as pcb_diff's polygon
comparison). A new region is a connected piece of G with positive area: its area, pos, bounds, contributing
items (meeting it with positive area) and the index of the region containing it, which is then grown. The
overlap does not grow exactly when G has zero area for every group, net and layer: overlap that stays,
shrinks or moves by no more than the tolerance gives no new region. data: {"tolerance", "fills":
{"geometry", "base"}, "layers", "groups", "geometry_sha256", "base_sha256", "overlaps": [{"group", "net",
"layer", "area_mm2", "base_area_mm2", "new_area_mm2", "regions", "new_regions"}] (every group, net and layer
with overlap in either state, in group, layer and net order), "counts": {group: {"regions", "area_mm2",
"new_regions", "new_area_mm2"}}}; without base, base_sha256, base_area_mm2, new_area_mm2, grown and
new_regions are null. Every candidate and contributing-item comparison is charged to budgets.max_pairs.
"""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import sys
import time

import shapely
from shapely.geometry import LineString, Point
from shapely.ops import nearest_points
from shapely.strtree import STRtree

from .pcb_contract import ContractError, validate_result
from .pcb_diff import _arc, changed_copper, diff
from .pcb_query import (COPPER_KINDS, FILL_STATES, Budgets, BudgetExceeded, Clock, check_budgets,
                        check_input_size, centreline, content_hash, execute, item_copper, known, load, quad_segs,
                        record_copper, refuse_like, resolve, stroke)


VERSION = {"proximity": "kai.pcb-proximity/1", "crossings": "kai.pcb-crossings/1", "rails": "kai.pcb-rails/1",
           "overlaps": "kai.pcb-overlaps/1"}
METHODS = ("overlap", "centreline")


# --- specification checks (callers' JSON, validated before geometry is used) ---

def _spec(value, name, budgets, hashes):
    if isinstance(value, (str, Path)):
        if Path(value).stat().st_size > budgets.max_input_bytes:
            raise BudgetExceeded(f"{name} JSON exceeds max_input_bytes")
        raw = Path(value).read_bytes()
        value = json.loads(raw.decode("utf-8"))
    elif isinstance(value, dict):
        raw = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    else:
        raise ContractError("/" + name, "expected a JSON object or the path of a JSON file")
    hashes[name] = hashlib.sha256(raw).hexdigest()
    return value


def _object(value, path, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ContractError(path, "expected exactly the fields " + ", ".join(fields))
    return value


def _strings(value, path, *, empty_list=False, empty_name=False):
    if (not isinstance(value, list) or (not value and not empty_list) or len(set(map(str, value))) != len(value)
            or any(not isinstance(v, str) or (not v and not empty_name) for v in value)):
        raise ContractError(path, "expected a list of unique names" + ("" if empty_list else " (nonempty)"))
    return value


def _positive(value, path, *, zero=False):
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= sys.float_info.max
            or (value == 0 and not zero)):
        raise ContractError(path, "expected a finite number " + (">= 0" if zero else "> 0"))
    return float(value)


def _groups(spec, path, geometry, fields):
    groups = spec["groups"]
    if not isinstance(groups, list) or not groups:
        raise ContractError(path, "expected a nonempty list of groups")
    seen = set()
    for i, group in enumerate(groups):
        p = f"{path}/{i}"
        _object(group, p, fields)
        if not isinstance(group["name"], str) or not group["name"] or group["name"] in seen:
            raise ContractError(p + "/name", "expected a unique nonempty name")
        seen.add(group["name"])
        known(_strings(group["nets"], p + "/nets", empty_name=True), geometry["nets"], "groups")
        if "layers" in group:
            known(_strings(group["layers"], p + "/layers"), geometry["layers"], "groups")
        if "exposure_mm" in group:
            _positive(group["exposure_mm"], p + "/exposure_mm", zero=True)
    return groups


def _policy(policy):
    if policy is None:
        return None
    _object(policy, "/parameters/grouping", ("method", "directions", "scope", "distance_mm", "metric", "quantum_mm"))
    if policy["method"] not in METHODS:
        raise ContractError("/parameters/grouping/method", "expected 'overlap' or 'centreline'")
    directions = policy["directions"]
    if (not isinstance(directions, list) or not directions
            or any(not isinstance(d, list) or len(d) != 2 or any(not isinstance(l, str) for l in d) or d[0] == d[1]
                   for d in directions)):
        raise ContractError("/parameters/grouping/directions", "expected [[sensitive_layer, aggressor_layer], ...]")
    if policy["scope"] != "aggressor_track":
        raise ContractError("/parameters/grouping/scope", "expected 'aggressor_track'")
    _positive(policy["distance_mm"], "/parameters/grouping/distance_mm", zero=True)
    if policy["metric"] not in ("chebyshev", "euclidean"):
        raise ContractError("/parameters/grouping/metric", "expected 'chebyshev' or 'euclidean'")
    if policy["quantum_mm"] is not None:
        _positive(policy["quantum_mm"], "/parameters/grouping/quantum_mm")
    return policy


# --- geometry helpers ---

def _tangent(track, point):
    """Unit direction of a track (start -> end) at the centreline point nearest `point`."""
    if track["kind"] == "segment":
        (sx, sy), (ex, ey) = track["start"], track["end"]
        length = math.hypot(ex - sx, ey - sy)
        return (ex - sx) / length, (ey - sy) / length
    (cx, cy), _, sweep = _arc(track)
    theta = math.atan2(point[1] - cy, point[0] - cx)
    sign = 1.0 if sweep > 0 else -1.0
    return -sign * math.sin(theta), sign * math.cos(theta)


def _angle(u, v):
    """Acute angle (degrees, 0..90) between two directions."""
    cos = min(1.0, abs(u[0] * v[0] + u[1] * v[1]))
    return math.degrees(math.acos(cos))


def _points(geom):
    if geom.is_empty:
        return []
    if geom.geom_type == "Point":
        return [(geom.x, geom.y)]
    return [p for g in getattr(geom, "geoms", ()) for p in _points(g)]


def _copper(sides, layers, tolerance, budgets, nets=None):
    """(net, identity, polygon) of every copper polygon of `nets` (every net when None) on `layers`; identity is
    {"kind", "id", "layer", "polygon": zone fill/graphic polygon index or None}."""
    for kind in COPPER_KINDS:
        for item, selected in sides[kind].values():
            if nets is not None and item["net"] not in nets:
                continue
            for layer, polys in item_copper(kind, item, selected, tolerance, budgets).items():
                if layer in layers:
                    for i, poly in enumerate(polys):
                        index = i if kind in ("zones", "copper_graphics") else None
                        yield item["net"], {"kind": kind, "id": item["id"], "layer": layer, "polygon": index}, poly


def _net_copper(sides, nets, layers, tolerance, budgets, *, pieces=False):
    """Copper of `nets` on `layers`: {layer: union}, or {layer: [(identity, polygon)]} with pieces=True."""
    out = defaultdict(list)
    for _, identity, poly in _copper(sides, layers, tolerance, budgets, nets):
        out[identity["layer"]].append((identity, poly))
    if pieces:
        return out
    return {layer: shapely.union_all([p for _, p in members]) for layer, members in out.items() if members}


# --- proximity ---

def proximity(base, new, groups, *, base_fills, new_fills, budgets=Budgets()) -> dict:
    """Gaps and exposure of added and changed-in-place copper to declared groups (module docstring)."""
    for name, value in (("base_fills", base_fills), ("new_fills", new_fills)):
        if value not in FILL_STATES:
            raise ContractError("/parameters/" + name, "expected 'saved' or 'refilled'")
    if not isinstance(groups, (str, Path, dict)):
        raise ContractError("/parameters/groups", "expected a JSON object or the path of a JSON file")
    parameters = {"base_fills": base_fills, "new_fills": new_fills,
                  "groups": "inline" if isinstance(groups, dict) else str(groups), "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        for role, value in (("base", base), ("new", new)):
            check_input_size(value, role, budgets)
        result = diff(base, new, base_fills=base_fills, new_fills=new_fills)
        hashes.update(result["input_hashes"])
        if not result["ok"]:
            refuse_like(result)
        selection = changed_copper(result)
        g = load(new, "new", COPPER_KINDS, {}, budgets)
        spec = _object(_spec(groups, "groups", budgets, hashes), "/groups", ("groups",))
        declared = _groups(spec, "/groups/groups", g, ("name", "nets", "layers", "exposure_mm"))
        tolerance = selection["tolerance"]
        sides = resolve(g, new_fills, "new")
        changed = [(cls, e) for cls in ("added", "modified", "fill_only") for e in selection[cls]]
        entries, summary = [], []
        for group in declared:
            merged = _net_copper(sides, set(group["nets"]), group["layers"], tolerance, budgets)
            reach = group["exposure_mm"]
            mine = []
            for cls, e in changed:
                record = e["after"]
                if record["net"] in group["nets"]:
                    continue
                copper = record_copper(e["kind"], record, tolerance, budgets)
                for layer in g["layers"]:
                    if layer not in merged or not copper.get(layer):
                        continue
                    clock.charge_pairs(1)
                    gap = shapely.union_all(copper[layer]).distance(merged[layer])
                    exposure = None
                    if e["kind"] == "tracks":
                        radius = reach + record["width"] / 2
                        near = merged[layer].buffer(radius, quad_segs=quad_segs(radius, tolerance))
                        exposure = centreline(record, tolerance, budgets).intersection(near).length
                    mine.append({"group": group["name"], "class": cls, "kind": e["kind"], "id": e["id"],
                                 "net": record["net"], "layer": layer, "gap_mm": gap, "exposure_mm": exposure,
                                 "within": gap <= reach})
            entries += mine
            summary.append({"group": group["name"], "entries": len(mine),
                            "min_gap_mm": min((m["gap_mm"] for m in mine), default=None),
                            "within": sum(m["within"] for m in mine),
                            "exposure_mm": sum(m["exposure_mm"] or 0.0 for m in mine)})
        return {"tolerance": tolerance, "fills": selection["fills"], "groups": declared,
                "changed": {cls: len(selection[cls]) for cls in ("added", "modified", "fill_only")},
                "entries": entries, "summary": summary}
    return execute(VERSION["proximity"], __file__, parameters, budgets, compute)


# --- crossings ---

def _parts(geom):
    if geom.is_empty:
        return []
    if geom.geom_type in ("Polygon", "LineString", "Point"):
        return [geom]
    return [p for g in getattr(geom, "geoms", ()) for p in _parts(g)]


def _ref(track):
    return {"id": track["id"], "net": track["net"], "layer": track["layer"], "kind": track["kind"],
            "width": track["width"]}


def _stroke_overlaps(s, a, ls, la, tolerance, budgets):
    """(piece, overlap site) for every positive-area piece of two tracks' plan-view copper overlap."""
    out = []
    if ls.distance(la) < (s["width"] + a["width"]) / 2:
        region = stroke(s, tolerance, budgets, ls).intersection(stroke(a, tolerance, budgets, la))
        for piece in _parts(region):
            if piece.geom_type != "Polygon" or piece.area <= 0:
                continue
            inside = la.intersection(piece)
            if inside.is_empty:
                rep = piece.representative_point()
                pos = la.interpolate(la.project(rep))
            else:
                pos = nearest_points(inside, ls)[0]
            on_s = ls.interpolate(ls.project(pos))
            out.append((piece, {"pos": [pos.x, pos.y], "area_mm2": piece.area,
                                "angle_deg": _angle(_tangent(s, (on_s.x, on_s.y)), _tangent(a, (pos.x, pos.y)))}))
    return out


def _pair_event(s, a, ls, la, tolerance, budgets):
    """Raw crossing event of a sensitive and an aggressor track, or None."""
    sites = {"centreline": [], "overlap": []}
    collinear = 0.0
    for part in _parts(ls.intersection(la)):
        if part.geom_type == "LineString":
            collinear += part.length
            continue
        p = (part.x, part.y)
        sites["centreline"].append({"pos": [p[0], p[1]], "angle_deg": _angle(_tangent(s, p), _tangent(a, p))})
    sites["overlap"] = [site for _, site in _stroke_overlaps(s, a, ls, la, tolerance, budgets)]
    if not sites["centreline"] and not sites["overlap"]:
        return None
    return {"sensitive": _ref(s), "aggressor": _ref(a), **sites, "collinear_mm": collinear}


def group_crossings(events, policy, *, budgets=Budgets()) -> dict:
    """Passes of raw crossing events under a declared grouping policy (module docstring); pure, raising
    BudgetExceeded when its comparisons exceed budgets.max_pairs or the time budget."""
    policy = _policy(policy)
    if policy is None:
        raise ContractError("/parameters/grouping", "a grouping policy must be declared")
    check_budgets(budgets)
    return _group(events, policy, Clock(time.perf_counter(), budgets))


def _group(events, policy, clock):
    directions = {tuple(d) for d in policy["directions"]}
    q, limit = policy["quantum_mm"], policy["distance_mm"]

    def close(a, b):
        dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
        return (max(dx, dy) if policy["metric"] == "chebyshev" else math.hypot(dx, dy)) < limit
    sites = defaultdict(list)
    for e in events:
        if (e["sensitive"]["layer"], e["aggressor"]["layer"]) not in directions:
            continue
        for site in e[policy["method"]]:
            pos = site["pos"] if q is None else [round(round(c / q) * q, 9) for c in site["pos"]]
            sites[(e["group"], e["aggressor"]["id"].lower())].append((e["sensitive"]["id"].lower(), pos, site, e))
    passes = []
    for (group, _), members in sorted(sites.items()):
        found = []
        for sid, pos, site, e in sorted(members, key=lambda m: (m[0], m[1])):
            clock.charge_pairs(len(found))
            for rep in found:
                if close(rep["pos"], pos):
                    rep["sites"] += 1
                    rep["sensitive"] = sorted(set(rep["sensitive"]) | {e["sensitive"]["id"]})
                    rep["sensitive_nets"] = sorted(set(rep["sensitive_nets"]) | {e["sensitive"]["net"]})
                    rep["angles_deg"].append(site["angle_deg"])
                    break
            else:
                found.append({"group": group, "aggressor": e["aggressor"]["id"], "aggressor_net": e["aggressor"]["net"],
                              "sensitive_layer": e["sensitive"]["layer"], "aggressor_layer": e["aggressor"]["layer"],
                              "pos": pos, "sites": 1, "sensitive": [e["sensitive"]["id"]],
                              "sensitive_nets": [e["sensitive"]["net"]], "angles_deg": [site["angle_deg"]]})
        passes += found
    counts = {}
    for p in passes:
        c = counts.setdefault(p["group"], {"passes": 0, "aggressor_nets": set()})
        c["passes"] += 1
        c["aggressor_nets"].add(p["aggressor_net"])
    return {"policy": policy, "passes": passes,
            "counts": {g: {"passes": c["passes"], "aggressor_nets": sorted(c["aggressor_nets"])}
                       for g, c in sorted(counts.items())}}


def crossings(geometry, spec, *, grouping=None, budgets=Budgets()) -> dict:
    """Raw track-pair crossing events in both layer directions, optionally grouped (module docstring)."""
    policy = _policy(grouping)
    if not isinstance(spec, (str, Path, dict)):
        raise ContractError("/parameters/spec", "expected a JSON object or the path of a JSON file")
    parameters = {"spec": "inline" if isinstance(spec, dict) else str(spec), "grouping": policy,
                  "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        g = load(geometry, "geometry", ("tracks",), hashes, budgets)
        s = _object(_spec(spec, "spec", budgets, hashes), "/spec", ("groups", "layers", "exclude_nets"))
        declared = _groups(s, "/spec/groups", g, ("name", "nets"))
        layers = _strings(s["layers"], "/spec/layers")
        known(layers, g["layers"], "spec")
        if len(layers) < 2:
            raise ContractError("/spec/layers", "crossings need at least two layers")
        exclude = _strings(s["exclude_nets"], "/spec/exclude_nets", empty_list=True, empty_name=True)
        known(exclude, g["nets"], "spec")
        if policy is not None:
            known({l for d in policy["directions"] for l in d}, layers, "grouping")
        tolerance = g["provenance"]["tolerance"]
        tracks = sorted((t for t in g["tracks"] if t["layer"] in layers), key=lambda t: t["id"].lower())
        lines = {t["id"]: centreline(t, tolerance, budgets) for t in tracks}
        events = []
        for group in declared:
            nets = set(group["nets"])
            sensitive = [t for t in tracks if t["net"] in nets]
            aggressors = [t for t in tracks if t["net"] not in nets and t["net"] not in exclude]
            if not sensitive or not aggressors:
                continue
            tree = STRtree([lines[a["id"]] for a in aggressors])
            reach = max(a["width"] for a in aggressors) / 2
            for s_track in sensitive:
                ls = lines[s_track["id"]]
                candidates = tree.query(ls, predicate="dwithin", distance=s_track["width"] / 2 + reach).tolist()
                clock.charge_pairs(len(candidates) + 1)
                for j in sorted(candidates):
                    a_track = aggressors[j]
                    if a_track["layer"] == s_track["layer"]:
                        continue
                    event = _pair_event(s_track, a_track, ls, lines[a_track["id"]], tolerance, budgets)
                    if event is not None:
                        events.append({"group": group["name"], **event})
        directions = defaultdict(int)  # "sensitive layer/aggressor layer" -> events
        for e in events:
            directions[f"{e['sensitive']['layer']}/{e['aggressor']['layer']}"] += 1
        data = {"tolerance": tolerance, "geometry_sha256": content_hash(g), "layers": layers, "groups": declared,
                "exclude_nets": exclude, "events": events,
                "counts": {"events": len(events), "by_direction": dict(sorted(directions.items())),
                           **{m: sum(len(e[m]) for e in events) for m in METHODS}},
                "grouping": _group(events, policy, clock) if policy is not None else None}
        return data
    return execute(VERSION["crossings"], __file__, parameters, budgets, compute)


# --- rails ---

RAIL_FIELDS = ("fills", "method", "layers", "reference_nets", "pairs", "pair_probe_mm", "pair_distance_mm",
               "sample_spacing_mm", "window_mm", "gap_mm", "min_width_mm", "search_mm")


def _rail_spec(spec, geometry):
    _object(spec, "/spec", RAIL_FIELDS)
    if spec["fills"] not in FILL_STATES:
        raise ContractError("/spec/fills", "expected 'saved' or 'refilled'")
    if spec["method"] not in METHODS:
        raise ContractError("/spec/method", "expected 'overlap' or 'centreline'")
    known(_strings(spec["layers"], "/spec/layers"), geometry["layers"], "spec")
    known(_strings(spec["reference_nets"], "/spec/reference_nets", empty_name=True), geometry["nets"], "spec")
    pairs = spec["pairs"]
    if (not isinstance(pairs, list) or any(not isinstance(p, list) or len(p) != 2 or p[0] == p[1] for p in pairs)
            or len({n for p in pairs for n in p}) != 2 * len(pairs)):
        raise ContractError("/spec/pairs", "expected [[net, partner net], ...] with every net in one pair at most")
    known({n for p in pairs for n in p}, geometry["nets"], "spec")
    numbers = {k: _positive(spec[k], "/spec/" + k, zero=k in ("window_mm", "gap_mm"))
               for k in RAIL_FIELDS[5:]}
    if numbers["search_mm"] < numbers["gap_mm"] + numbers["min_width_mm"]:
        raise ContractError("/spec/search_mm", "the ray must reach gap_mm + min_width_mm")
    if not geometry["provenance"]["tolerance"] <= numbers["sample_spacing_mm"] <= 2 * numbers["window_mm"]:
        raise ContractError("/spec/sample_spacing_mm", "expected the extraction tolerance <= spacing <= 2 * window_mm")
    return dict(spec, **numbers)


def _window_samples(track, anchor, spacing, window, clock):
    """[(point, unit direction)] of the track's samples - every `spacing` mm from its start, along the arc for
    arcs - within `window` of `anchor`. Their index ranges are found first and charged to the pair budget
    before any sample is generated."""
    ax, ay = anchor
    if track["kind"] == "segment":
        (sx, sy), (ex, ey) = track["start"], track["end"]
        length = math.hypot(ex - sx, ey - sy)
        u = ((ex - sx) / length, (ey - sy) / length)
        along, off = (ax - sx) * u[0] + (ay - sy) * u[1], abs((ax - sx) * u[1] - (ay - sy) * u[0])
        half = math.sqrt(window * window - off * off) if off <= window else None
        spans = [] if half is None else [(along - half, along + half)]

        def at(s):
            return (sx + u[0] * s, sy + u[1] * s), u
    else:
        (cx, cy), r, sweep = _arc(track)
        sign, start = (1.0 if sweep > 0 else -1.0), math.atan2(track["start"][1] - cy, track["start"][0] - cx)
        length, d = r * abs(sweep), math.hypot(ax - cx, ay - cy)
        # |P(t) - anchor| <= window  <=>  cos(t - m) >= c, t the angle along the sweep, m the anchor's.
        c = (r * r + d * d - window * window) / (2 * r * d) if d else (-1.0 if r <= window else 2.0)
        if c > 1:
            spans = []
        elif c <= -1:
            spans = [(0.0, length)]
        else:
            m, delta = (sign * (math.atan2(ay - cy, ax - cx) - start)) % math.tau, math.acos(c)
            spans = [(r * (m - delta + k), r * (m + delta + k)) for k in (-math.tau, 0.0, math.tau)]

        def at(s):
            theta = start + sign * s / r
            return ((cx + r * math.cos(theta), cy + r * math.sin(theta)),
                    (-sign * math.sin(theta), sign * math.cos(theta)))
    last, ranges = int(length / spacing), []
    for lo, hi in spans:  # one index of slack each way; the exact distance test below decides
        k0, k1 = max(0, math.floor(lo / spacing) - 1), min(last, math.ceil(hi / spacing) + 1)
        if k0 <= k1:
            ranges.append((k0, k1))
    merged = []
    for k0, k1 in sorted(ranges):
        if merged and k0 <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], k1))
        else:
            merged.append((k0, k1))
    clock.charge_pairs(sum(k1 - k0 + 1 for k0, k1 in merged))
    out = []
    for k0, k1 in merged:
        for k in range(k0, k1 + 1):
            p, u = at(min(k * spacing, length))
            if math.dist(p, anchor) <= window:
                out.append((p, u))
    return out


def _ray(p, v, half, spec, tree, members, clock):
    """(gap, width, reaches_end, identities) of the rail copper on one normal ray, or None without copper."""
    start = (p[0] + v[0] * half, p[1] + v[1] * half)
    ray = LineString([start, (start[0] + v[0] * spec["search_mm"], start[1] + v[1] * spec["search_mm"])])
    intervals = []
    hits = tree.query(ray, predicate="intersects").tolist()
    clock.charge_pairs(len(hits))
    for j in hits:
        for part in _parts(ray.intersection(members[j][1])):
            along = [ray.project(Point(c)) for c in part.coords]
            intervals.append((min(along), max(along), j))
    if not intervals:
        return None
    intervals.sort()
    begin, end, used = intervals[0][0], intervals[0][1], {intervals[0][2]}
    for lo, hi, j in intervals[1:]:
        if lo > end:
            break
        end, used = max(end, hi), used | {j}
    reaches = end >= spec["search_mm"] - 1e-9
    return begin, end - begin, reaches, [members[j][0] for j in sorted(used)]


def _side(results, spec):
    judged = [r for r in results if r != "inner"]
    out = {"samples": len(results), "judged": len(judged), "present": 0, "status": "no_samples",
           "present_at_every_sample": False, "min_gap_mm": None, "max_gap_mm": None, "min_width_mm": None,
           "min_width_is_lower_bound": False, "meets_min_width": False, "copper": []}
    if results and not judged:
        out["status"] = "inner"
    if not judged:
        return out
    found = [r for r in judged if r is not None]
    present = [r for r in found if r[0] <= spec["gap_mm"]]
    out["present"] = len(present)
    out["status"] = "rail" if len(present) == len(judged) else "partial" if present else "none"
    out["present_at_every_sample"] = out["status"] == "rail"
    if found:
        out["min_gap_mm"], out["max_gap_mm"] = min(r[0] for r in found), max(r[0] for r in found)
    if present:
        narrowest = min(present, key=lambda r: (r[1], not r[2]))
        out["min_width_mm"], out["min_width_is_lower_bound"] = narrowest[1], narrowest[2]
        out["meets_min_width"] = (out["present_at_every_sample"]
                                  and all(r[1] >= spec["min_width_mm"] - 1e-9 for r in present))
        identities = {json.dumps(i, sort_keys=True): i for r in present for i in r[3]}
        out["copper"] = [identities[k] for k in sorted(identities)]
    return out


def _exterior_ok(member):
    """A member passes when it has samples and a side that is not inner, each such side a wide-enough rail."""
    outer = [side for side in member["sides"].values() if side["status"] != "inner"]
    return bool(outer) and all(side["status"] == "rail" and side["meets_min_width"] for side in outer)


def rails(geometry, crossings_result, spec, *, budgets=Budgets()) -> dict:
    """Reference rails beside the sensitive line at every crossing site (module docstring)."""
    for name, value in (("crossings_result", crossings_result), ("spec", spec)):
        if not isinstance(value, (str, Path, dict)):
            raise ContractError("/parameters/" + name, "expected a JSON object or the path of a JSON file")
    parameters = {"crossings_result": "inline" if isinstance(crossings_result, dict) else str(crossings_result),
                  "spec": "inline" if isinstance(spec, dict) else str(spec), "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        g = load(geometry, "geometry", COPPER_KINDS, hashes, budgets)
        tolerance = g["provenance"]["tolerance"]
        crossed = _spec(crossings_result, "crossings", budgets, hashes)
        try:
            validate_result(crossed)
        except ContractError as exc:
            raise ContractError("/crossings" + exc.path, exc.reason) from None
        if not crossed["ok"] or crossed["schema_version"] != VERSION["crossings"]:
            raise ContractError("/crossings", "a complete, successful kai.pcb-crossings/1 result is required")
        board = g["provenance"]["input_hashes"].get("board")
        if not board or crossed["input_hashes"].get("geometry/board") != board:
            raise ContractError("/crossings/input_hashes", "the crossings were computed for another board")
        data = crossed["data"]
        if data["tolerance"] != tolerance:
            raise ContractError("/crossings/data/tolerance", "the crossings were computed at another tolerance")
        digest = content_hash(g)
        if data.get("geometry_sha256") != digest:
            raise ContractError("/crossings/data/geometry_sha256",
                                "the crossings were computed for another geometry state")
        tracks = {t["id"].lower(): t for t in g["tracks"]}
        for ei, event in enumerate(data["events"]):
            for role in ("sensitive", "aggressor"):
                track = tracks.get(str(event[role]["id"]).lower())
                if track is None or _ref(track) != event[role]:
                    raise ContractError(f"/crossings/data/events/{ei}/{role}",
                                        "track reference differs from this geometry")
        s = _rail_spec(_spec(spec, "spec", budgets, hashes), g)
        sides = resolve(g, s["fills"], "geometry")
        reference = _net_copper(sides, set(s["reference_nets"]), s["layers"], tolerance, budgets, pieces=True)
        trees = {layer: (STRtree([p for _, p in pieces]), pieces) for layer, pieces in reference.items()}
        partner = {a: b for pair in s["pairs"] for a, b in (pair, pair[::-1])}
        lines = {}

        def net_lines(net, layer):
            if (net, layer) not in lines:
                lines[(net, layer)] = [(t, centreline(t, tolerance, budgets)) for t in g["tracks"]
                                       if t["net"] == net and t["layer"] == layer]
            return lines[(net, layer)]

        def judge(net, other, anchor, direction, layer):
            """Both sides of one member at its anchor; a side towards the `other` member's net is inner."""
            tree, pieces = trees.get(layer, (STRtree([]), []))
            near_other = []
            if other is not None:
                candidates = net_lines(other, layer)
                clock.charge_pairs(len(candidates))
                reach = s["window_mm"] + s["pair_probe_mm"] + s["pair_distance_mm"]
                near_other = [l for _, l in candidates if l.distance(anchor) <= reach]
            own = net_lines(net, layer)
            clock.charge_pairs(len(own))
            results = {"+": [], "-": []}
            for t, t_line in own:
                if t_line.distance(anchor) > s["window_mm"]:
                    continue
                for p, u in _window_samples(t, (anchor.x, anchor.y), s["sample_spacing_mm"], s["window_mm"], clock):
                    if u[0] * direction[0] + u[1] * direction[1] < 0:
                        u = (-u[0], -u[1])
                    clock.charge_pairs(2 * len(near_other))
                    for name, sign in (("+", 1.0), ("-", -1.0)):
                        v = (-u[1] * sign, u[0] * sign)
                        probe = Point(p[0] + v[0] * s["pair_probe_mm"], p[1] + v[1] * s["pair_probe_mm"])
                        if any(l.distance(probe) < s["pair_distance_mm"] for l in near_other):
                            results[name].append("inner")
                        else:
                            results[name].append(_ray(p, v, t["width"] / 2, s, tree, pieces, clock))
            return {name: _side(r, s) for name, r in results.items()}
        sites = []
        for ei, event in enumerate(data["events"]):
            if event["sensitive"]["layer"] not in s["layers"]:
                continue
            track = tracks[event["sensitive"]["id"].lower()]
            net, layer = track["net"], track["layer"]
            line, mate = centreline(track, tolerance, budgets), partner.get(net)
            for si, site in enumerate(event[s["method"]]):
                clock.check()
                anchor = line.interpolate(line.project(Point(site["pos"])))
                direction = _tangent(track, (anchor.x, anchor.y))
                members = [{"net": net, "role": "sensitive", "anchor": [anchor.x, anchor.y],
                            "sides": judge(net, mate, anchor, direction, layer)}]
                if mate is not None:
                    candidates = net_lines(mate, layer)
                    clock.charge_pairs(len(candidates))
                    near = min(((l.distance(anchor), i) for i, (_, l) in enumerate(candidates)), default=None)
                    if near is not None and near[0] <= s["pair_probe_mm"] + s["pair_distance_mm"]:
                        other = candidates[near[1]][1]
                        at = other.interpolate(other.project(anchor))
                        members.append({"net": mate, "role": "partner", "anchor": [at.x, at.y],
                                        "sides": judge(mate, net, at, direction, layer)})
                sites.append({"event": ei, "site": si, "group": event["group"], "pos": site["pos"],
                              "angle_deg": site["angle_deg"], "sensitive": event["sensitive"],
                              "aggressor": event["aggressor"], "coupled": len(members) == 2, "members": members,
                              "exterior_ok": all(_exterior_ok(m) for m in members)})
        return {"tolerance": tolerance, "geometry_sha256": digest, "spec": s, "sites": sites,
                "summary": {"sites": len(sites), "exterior_ok": sum(x["exterior_ok"] for x in sites),
                            "failing": [[x["event"], x["site"]] for x in sites if not x["exterior_ok"]]}}
    return execute(VERSION["rails"], __file__, parameters, budgets, compute)


# --- overlaps ---

def _overlap_spec(spec, geometry):
    s = _object(spec, "/spec", ("groups", "layers"))
    declared = _groups(s, "/spec/groups", geometry, ("name", "nets", "reference_nets"))
    for i, group in enumerate(declared):
        path = f"/spec/groups/{i}/reference_nets"
        known(_strings(group["reference_nets"], path, empty_list=True, empty_name=True), geometry["nets"], "spec")
        if set(group["reference_nets"]) & set(group["nets"]):
            raise ContractError(path, "a group's reference nets are not its nets")
    layers = _strings(s["layers"], "/spec/layers")
    known(layers, geometry["layers"], "spec")
    if len(layers) < 2:
        raise ContractError("/spec/layers", "overlaps need at least two layers")
    return declared, layers


def _polys(geom):
    """The positive-area polygons of a shapely result (none for None)."""
    return [] if geom is None else [p for p in _parts(geom) if p.geom_type == "Polygon" and p.area > 0]


def _layer_copper(g, fills, role, layers, budgets):
    """{layer: [(net, identity, polygon)]} of every copper item in one fill state, and an STRtree per layer."""
    copper = defaultdict(list)
    for net, identity, poly in _copper(resolve(g, fills, role), layers, g["provenance"]["tolerance"], budgets):
        copper[identity["layer"]].append((net, identity, poly))
    return copper, {layer: STRtree([p for _, _, p in members]) for layer, members in copper.items()}


def _overlaps_of(copper, trees, declared, layers, clock):
    """{(group, net, layer): positive-area overlap of the net's copper with the group's projection} of one state."""
    out = {}
    for group in declared:
        nets = set(group["nets"])
        exempt = nets | set(group["reference_nets"])
        own = {l: shapely.union_all([p for net, _, p in copper.get(l, ()) if net in nets]) for l in layers}
        for layer in layers:
            projection = shapely.union_all([own[l] for l in layers if l != layer])
            if projection.is_empty or layer not in trees:
                continue
            hits = trees[layer].query(projection, predicate="intersects").tolist()
            clock.charge_pairs(len(hits) + 1)
            per_net = defaultdict(list)
            for j in sorted(hits):
                net, _, poly = copper[layer][j]
                if net not in exempt:
                    per_net[net].append(poly)
            for net, polys in per_net.items():
                pieces = _polys(shapely.union_all(polys).intersection(projection))
                if pieces:
                    out[(group["name"], net, layer)] = shapely.union_all(pieces)
    return out


def _meeting(geom, copper, trees, layers, nets, clock):
    """Copper items of `nets` on `layers` whose copper meets geom with positive area, as identities with nets."""
    found = {}
    for layer in layers:
        if layer not in trees:
            continue
        hits = trees[layer].query(geom, predicate="intersects").tolist()
        clock.charge_pairs(len(hits))
        for j in sorted(hits):
            net, identity, poly = copper[layer][j]
            if net in nets and poly.intersection(geom).area > 0:
                key = (identity["kind"], identity["id"].lower(), layer, -1 if identity["polygon"] is None
                       else identity["polygon"])
                found[key] = {"kind": identity["kind"], "id": identity["id"], "net": net, "layer": layer,
                              "polygon": identity["polygon"]}
    return [found[key] for key in sorted(found)]


def _region(piece, items):
    p = piece.representative_point()
    return {"area_mm2": piece.area, "pos": [p.x, p.y], "bounds": list(piece.bounds), "items": items}


def overlaps(geometry, spec, *, fills, base=None, base_fills=None, budgets=Budgets()) -> dict:
    """Overlaps of other nets' copper with each group's copper projected onto the other layers, and their growth
    from base (module docstring)."""
    if fills not in FILL_STATES:
        raise ContractError("/parameters/fills", "expected 'saved' or 'refilled'")
    if (base is None) != (base_fills is None) or (base is not None and base_fills not in FILL_STATES):
        raise ContractError("/parameters/base_fills", "expected 'saved' or 'refilled' with base, nothing without")
    if not isinstance(spec, (str, Path, dict)):
        raise ContractError("/parameters/spec", "expected a JSON object or the path of a JSON file")
    parameters = {"spec": "inline" if isinstance(spec, dict) else str(spec), "fills": fills,
                  "base_fills": base_fills, "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        g = load(geometry, "geometry", COPPER_KINDS, hashes, budgets)
        declared, layers = _overlap_spec(_spec(spec, "spec", budgets, hashes), g)
        tolerance = g["provenance"]["tolerance"]
        gb = None if base is None else load(base, "base", COPPER_KINDS, hashes, budgets)
        if gb is not None:
            for key in ("tolerance", "kicad_version"):
                if gb["provenance"][key] != g["provenance"][key]:
                    raise ContractError("/base/provenance/" + key,
                                        f"inputs differ in {key} ({gb['provenance'][key]!r} vs "
                                        f"{g['provenance'][key]!r}); not comparable on equal terms")
            if gb["frame"] != g["frame"]:
                raise ContractError("/base/frame", "inputs use different board frames; not comparable on equal terms")
            known(layers, gb["layers"], "spec")
        for role, value in (("geometry", g), ("base", gb)):
            if value is not None and value["provenance"]["simulated_removals"]:
                warnings.append(f"{role} geometry is counterfactual "
                                f"({len(value['provenance']['simulated_removals'])} simulated removals)")
        copper, trees = _layer_copper(g, fills, "geometry", layers, budgets)
        found = _overlaps_of(copper, trees, declared, layers, clock)
        before = {} if gb is None else _overlaps_of(*_layer_copper(gb, base_fills, "base", layers, budgets),
                                                    declared, layers, clock)
        tracks = {t["id"]: t for t in g["tracks"]}
        lines = {}

        def line(track):
            if track["id"] not in lines:
                lines[track["id"]] = centreline(track, tolerance, budgets)
            return lines[track["id"]]

        def sites(piece, items):
            """Overlap sites of the (group track, net track) pairs among a region's items inside it."""
            sens = [tracks[i["id"]] for i in items["group"] if i["kind"] == "tracks"]
            aggr = [tracks[i["id"]] for i in items["net"] if i["kind"] == "tracks"]
            clock.charge_pairs(len(sens) * len(aggr))
            out = []
            for s in sens:
                for a in aggr:
                    for part, site in _stroke_overlaps(s, a, line(s), line(a), tolerance, budgets):
                        if part.intersection(piece).area > 0:
                            out.append({"sensitive": _ref(s), "aggressor": _ref(a), **site})
            return out

        def items(piece, group, net, layer):
            return {"net": _meeting(piece, copper, trees, [layer], {net}, clock),
                    "group": _meeting(piece, copper, trees, [l for l in layers if l != layer], set(group["nets"]),
                                      clock)}

        order = {group["name"]: i for i, group in enumerate(declared)}
        counts = {group["name"]: {"regions": 0, "area_mm2": 0.0, "new_regions": None if gb is None else 0,
                                  "new_area_mm2": None if gb is None else 0.0} for group in declared}
        entries = []
        for name, net, layer in sorted(set(found) | set(before),
                                       key=lambda k: (order[k[0]], layers.index(k[2]), k[1])):
            group, here, then = declared[order[name]], found.get((name, net, layer)), before.get((name, net, layer))
            pieces = sorted(_polys(here), key=lambda p: p.bounds)
            regions = []
            for piece in pieces:
                region = _region(piece, items(piece, group, net, layer))
                regions.append({**region, "grown": None if gb is None else False,
                                "sites": sites(piece, region["items"])})
            entry = {"group": name, "net": net, "layer": layer, "area_mm2": 0.0 if here is None else here.area,
                     "base_area_mm2": None, "new_area_mm2": None, "regions": regions, "new_regions": None}
            if gb is not None:
                growth = here if then is None or here is None else here.difference(then.buffer(tolerance))
                grown = sorted(_polys(growth), key=lambda p: p.bounds)
                entry.update(base_area_mm2=0.0 if then is None else then.area,
                             new_area_mm2=sum(p.area for p in grown), new_regions=[])
                for piece in grown:
                    clock.charge_pairs(len(pieces))
                    inside = next((i for i, r in enumerate(pieces) if r.intersection(piece).area > 0), None)
                    if inside is not None:
                        regions[inside]["grown"] = True
                    entry["new_regions"].append({**_region(piece, items(piece, group, net, layer)), "region": inside})
                counts[name]["new_regions"] += len(grown)
                counts[name]["new_area_mm2"] += entry["new_area_mm2"]
            counts[name]["regions"] += len(regions)
            counts[name]["area_mm2"] += entry["area_mm2"]
            entries.append(entry)
        return {"tolerance": tolerance, "fills": {"geometry": fills, "base": base_fills}, "layers": layers,
                "groups": declared, "geometry_sha256": content_hash(g),
                "base_sha256": None if gb is None else content_hash(gb), "overlaps": entries, "counts": counts}
    return execute(VERSION["overlaps"], __file__, parameters, budgets, compute)
