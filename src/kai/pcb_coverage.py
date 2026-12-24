"""Plan-view coverage of traces by a declared reference layer, and their layer transitions (diagnostic).

Public API (CLI: kai pcb coverage):
  coverage(geometry, spec, *, budgets=Budgets()) -> P1 result envelope, schema_version kai.pcb-coverage-result/1

Inputs, validation, refusals and fill-state pairing are pcb_query's (copper kinds and the outline are required).
Spec kai.pcb-coverage/1, every field required, nothing inferred (a wrong reference layer would give a confident
wrong answer, so there is no default layer map):
  {"schema", "fills": "saved"|"refilled", "reference_nets": [net, ...],
   "items": [{"nets": [net, ...], "layer": copper layer, "reference_layer": another copper layer}, ...],
   "launch_mm": >= 0, at most the diagonal of the board outline}
A net and layer may be listed against several reference layers; a repeated (net, layer, reference_layer) is refused.

Reference copper is all copper of reference_nets on the reference layer in the selected fill state (zone fills, pads,
vias, tracks, graphics). A piece is same-net copper connected on that layer alone, joined as pcb_connectivity joins
it (at most twice the extraction tolerance apart); vias may join pieces that are separate here.

rows, one per net and item:
  state   computed; no_reference_copper (nothing on the reference layer, so all of the trace is uncovered); or
          no_tracks (nothing measured, every measure is null: never a clean result).
  reference {copper_mm2, board_share: that copper / the board outline area}, always shown: a layer that is not a
          plane shows here, no threshold judges it.
  routed_mm, uncovered_mm   track centreline length (stacked tracks count each), and the part not over reference copper.
  beyond_launch_mm   the uncovered part farther than launch_mm from the centre of every via of the net that passes
          through both layers (only such a via cuts an antipad into the reference). A mask, never a replacement:
          uncovered_mm stays unmasked.
  spans   uncovered centreline, followed across tracks where exactly two uncovered ends meet: start, end,
          length_mm, beyond_launch_mm and the track UUIDs in order.
  copper_mm2, uncovered_copper_mm2   trace copper at its full width, and the part not over the reference (it shows an
          edge that runs off the reference while the centreline is covered; own antipads are included).
  pieces  reference pieces under the centreline: net, area_mm2 and covered_mm.
  unmeasured   zone fill and graphic copper of the net on the layer, by UUID: not part of any figure (warned).

transitions, per via or plated through-hole pad (barrel) of the listed nets and per pair of layers where a track of
the net meets it, for every declared reference layer of each. The reference at the barrel is the piece covering the
net's centreline nearest to it on that layer (all pieces within the tolerance of the nearest), among the tracks
joined to the barrel by the net's copper on that layer; another branch of the net says nothing about this barrel.
  state   joined: distance_mm, centre to centre, to the nearest barrel of the reference net that reaches the
          reference pieces of both sides; same_reference (one piece serves both sides); reference_net_changes;
          no_joining_barrel; no_reference (nothing covers the net on one side); needs_input (undeclared_layers: a
          joined layer has no item for this net); unmeasured (tracks on at most one layer, but other copper on
          unmeasured_layers); single_layer (tracks on at most one layer and no other copper, nothing to compare).
  unmeasured_layers   layers without a track at the barrel where it meets zone, pad or graphic copper of the net: a
          layer change that is not compared (warned).

Lengths are true lengths (arcs: radius x sweep); boundaries carry the recorded extraction tolerance. Plan-view
geometry only: NOT_ASSESSED lists what no figure here says anything about. Nothing here is a gate.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations, product
import math

import shapely
from shapely.geometry import MultiPolygon, Point
from shapely.strtree import STRtree

from .pcb_connectivity import _Find
from .pcb_contract import ContractError
from .pcb_diff import track_length
from .pcb_query import (COPPER_KINDS, FILL_STATES, Budgets, centreline, check_budgets, drill_shape, execute, known,
                        load, polygons, quad_segs, resolve, stroke)
from .pcb_sensitive import _net_copper, _object, _parts, _polys, _positive, _strings


SCHEMA = "kai.pcb-coverage/1"
VERSION = "kai.pcb-coverage-result/1"
NOT_ASSESSED = ("RF performance, matching and antenna efficiency: not assessed",
                "charging safety and converter stability: not assessed",
                "solder joint strength, voiding and wicking: not assessed",
                "real return-current distribution and EMI: not assessed")
UNIT_MM = 1e-6  # KiCad's board unit: shorter centreline pieces are arithmetic noise


def validate_spec(spec):
    """Shape of a coverage spec (module docstring); names are checked against the geometry by coverage()."""
    _object(spec, "/spec", ("schema", "fills", "reference_nets", "items", "launch_mm"))
    if spec["schema"] != SCHEMA:
        raise ContractError("/spec/schema", f"expected {SCHEMA}")
    if spec["fills"] not in FILL_STATES:
        raise ContractError("/spec/fills", "expected 'saved' or 'refilled'")
    references = _strings(spec["reference_nets"], "/spec/reference_nets")
    _positive(spec["launch_mm"], "/spec/launch_mm", zero=True)
    if not isinstance(spec["items"], list) or not spec["items"]:
        raise ContractError("/spec/items", "expected a nonempty list")
    seen = set()
    for i, item in enumerate(spec["items"]):
        path = f"/spec/items/{i}"
        _object(item, path, ("nets", "layer", "reference_layer"))
        if set(_strings(item["nets"], path + "/nets")) & set(references):
            raise ContractError(path + "/nets", "a reference net cannot be measured against itself")
        _strings([item["layer"], item["reference_layer"]], path)  # two different names
        rows = {(net, item["layer"], item["reference_layer"]) for net in item["nets"]}
        if rows & seen:
            raise ContractError(path, "a net, layer and reference layer are listed twice")
        seen |= rows
    return spec


def _connected(copper, tolerance, clock):
    """The connected pieces of one net's merged copper (or None) on one layer."""
    parts = _polys(copper)
    find, tree = _Find(), STRtree(parts)
    groups = defaultdict(list)
    for i, part in enumerate(parts):
        near = tree.query(part, predicate="dwithin", distance=2 * tolerance)
        clock.charge_pairs(len(near))
        for j in near.tolist():
            find.join(i, j)
    for i, part in enumerate(parts):
        groups[find.root(i)].append(part)
    return [MultiPolygon(group) for _, group in sorted(groups.items())]


def _spans(bare):
    """Uncovered pieces {"ends": (a, b), "length", "beyond", "track"} chained where exactly two ends meet."""
    at = defaultdict(list)
    for i, piece in enumerate(bare):
        for e, (x, y) in enumerate(piece["ends"]):
            at[(round(x / UNIT_MM), round(y / UNIT_MM))].append((i, e))
    link = {}
    for ends in at.values():
        if len(ends) == 2:
            link[ends[0]], link[ends[1]] = ends[1], ends[0]
    keys = [(i, e) for i in range(len(bare)) for e in (0, 1)]
    out, used = [], set()
    for i, e in sorted(keys, key=lambda k: k in link):  # free ends first; what is left are closed loops
        if i in used:
            continue
        start, chain = bare[i]["ends"][e], []
        while i not in used:
            used.add(i)
            chain.append(bare[i])
            end = bare[i]["ends"][1 - e]
            i, e = link.get((i, 1 - e), (i, e))
        out.append({"start": list(start), "end": list(end), "length_mm": sum(p["length"] for p in chain),
                    "beyond_launch_mm": sum(p["beyond"] for p in chain),
                    "tracks": list(dict.fromkeys(p["track"] for p in chain))})
    return sorted(out, key=lambda s: (-s["length_mm"], s["start"], s["end"]))


def _barrels(sides, nets):
    """[(kind, item, selected copper, drill)] of the plated barrels of `nets`."""
    out = []
    for kind in ("vias", "pads"):
        for _, (item, selected) in sorted(sides[kind].items()):
            if item["net"] in nets and (kind == "vias" or item["plated"]):
                drill = item["drill"] if kind == "pads" else {"pos": item["pos"], "size": [item["drill"]] * 2,
                                                              "rotation": 0}
                out.append((kind, item, selected, drill))
    return out


def coverage(geometry, spec, *, budgets=Budgets()) -> dict:
    """Reference coverage per trace and reference joints at layer transitions (module docstring)."""
    validate_spec(spec)
    parameters = {"spec": spec, "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        g = load(geometry, "geometry", (*COPPER_KINDS, "outline"), hashes, budgets)
        references, items, launch = set(spec["reference_nets"]), spec["items"], spec["launch_mm"]
        listed = {net for item in items for net in item["nets"]}
        known(references | listed, g["nets"], "spec")
        known({item[k] for item in items for k in ("layer", "reference_layer")}, g["layers"], "spec")
        tolerance, order = g["provenance"]["tolerance"], g["layers"]
        sides = resolve(g, spec["fills"], "geometry")
        if not g["outline"]:
            raise ContractError("/geometry/outline", "no board outline: the reference share cannot be computed")
        board = MultiPolygon(polygons(g["outline"]))
        if launch > math.dist(board.bounds[:2], board.bounds[2:]):
            raise ContractError("/spec/launch_mm", "larger than the board: it would mask every uncovered length")
        reference = {}
        for layer in sorted({item["reference_layer"] for item in items}):
            pieces = [(net, piece) for net in sorted(references) for piece in _connected(
                _net_copper(sides, {net}, [layer], tolerance, budgets).get(layer), tolerance, clock)]
            reference[layer] = shapely.union_all([p for _, p in pieces]), pieces
        trees = {layer: STRtree([p for _, p in pieces]) for layer, (_, pieces) in reference.items()}
        traces = defaultdict(list)  # (net, layer) -> [(track, centreline, copper)]
        for track in g["tracks"]:
            if track["net"] in listed:
                line = centreline(track, tolerance, budgets)
                traces[(track["net"], track["layer"])].append(
                    (track, line, stroke(track, tolerance, budgets, line)))
        own = {}  # listed net -> layer -> ([(identity, copper polygon)], tree of the connected pieces)
        for net in sorted(listed):
            clock.check()
            own[net] = {layer: (members, STRtree(_connected(shapely.union_all([p for _, p in members]), tolerance,
                                                            clock)))
                        for layer, members in _net_copper(sides, {net}, order, tolerance, budgets, pieces=True).items()}
        covered = {}  # (net, layer, reference layer) -> {piece index: [(own piece indices, covered centreline)]}

        def measure(net, layer, ref_layer):
            union, pieces = reference[ref_layer]
            row = {"net": net, "layer": layer, "reference_layer": ref_layer, "state": "computed",
                   "reference": {"copper_mm2": union.area, "board_share": union.area / board.area},
                   **dict.fromkeys(("routed_mm", "uncovered_mm", "beyond_launch_mm", "spans", "copper_mm2",
                                    "uncovered_copper_mm2", "pieces")),
                   "unmeasured": {
                       "zones": [z["id"] for z, fill in sides["zones"].values()
                                 if z["net"] == net and not z["rule_area"] and fill.get(layer)],
                       "copper_graphics": [c["id"] for c, _ in sides["copper_graphics"].values()
                                           if c["net"] == net and c["layer"] == layer]}}
            under = covered[(net, layer, ref_layer)] = defaultdict(list)
            tracks = traces.get((net, layer), [])
            if not tracks:
                row["state"] = "no_tracks"
                warnings.append(f"{net!r} has no tracks on {layer}: nothing was measured")
                return row
            if any(row["unmeasured"].values()):
                warnings.append(f"{net!r} has zone or graphic copper on {layer}: not part of any figure")
            if not pieces:
                row["state"] = "no_reference_copper"
                warnings.append(f"{ref_layer} has no copper of the reference nets: {net!r} on {layer} is uncovered")
            mask = shapely.union_all([
                Point(v["pos"]).buffer(launch, quad_segs=quad_segs(launch, tolerance))  # inscribed: never masks more
                for v, _ in sides["vias"].values()
                if launch and v["net"] == net and layer in v["layers"] and ref_layer in v["layers"]])
            bare, lengths = [], Counter()
            for track, line, _ in tracks:
                scale = track_length(track) / line.length  # arcs are inscribed polylines
                mine = set(own[net][layer][1].query(line, predicate="intersects").tolist())
                hits = trees[ref_layer].query(line, predicate="intersects").tolist()
                clock.charge_pairs(len(hits) + 1)
                for i in hits:
                    part = line.intersection(pieces[i][1])
                    if part.length > UNIT_MM:
                        under[i].append((mine, part))
                        lengths[i] += part.length * scale
                for part in _parts(line.difference(union)):
                    if part.length > UNIT_MM:
                        bare.append({"ends": (part.coords[0], part.coords[-1]), "length": part.length * scale,
                                     "beyond": part.difference(mask).length * scale, "track": track["id"]})
            copper = shapely.union_all([c for _, _, c in tracks])
            row.update(routed_mm=sum(track_length(t) for t, _, _ in tracks),
                       uncovered_mm=sum(p["length"] for p in bare), beyond_launch_mm=sum(p["beyond"] for p in bare),
                       spans=_spans(bare), copper_mm2=copper.area,
                       uncovered_copper_mm2=copper.difference(union).area,
                       pieces=[{"net": pieces[i][0], "area_mm2": pieces[i][1].area, "covered_mm": lengths[i]}
                               for i in sorted(lengths, key=lambda i: (-lengths[i], i))])
            return row

        def nearest(net, layer, ref_layer, centre, joined):
            """Indices of the reference pieces covering the net's centreline nearest to a barrel, along the copper
            pieces the barrel joins."""
            near = [(centre.distance(part), i) for i, parts in covered[(net, layer, ref_layer)].items()
                    for mine, part in parts if mine & joined]
            distances = {i: d for d, i in sorted(near, reverse=True)}  # the smallest per piece is kept
            clock.charge_pairs(len(near) + 1)
            limit = min(distances.values(), default=0) + tolerance
            return {i for i, d in distances.items() if d <= limit}

        returns = _barrels(sides, references)
        reaches = {}  # (barrel index, reference layer) -> pieces that barrel reaches there

        def reached(index, layer):
            if (index, layer) not in reaches:
                _, item, _, drill = returns[index]
                hits = (trees[layer].query(drill_shape(drill, tolerance), predicate="dwithin",
                                           distance=2 * tolerance).tolist() if layer in item["layers"] else [])
                clock.charge_pairs(len(hits) + 1)
                reaches[(index, layer)] = {i for i in hits if reference[layer][1][i][0] == item["net"]}
            return reaches[(index, layer)]

        def join(entry, net, centre, joined):
            (la, lb), (ra, rb) = entry["layers"], entry["reference_layers"]
            pa, pb = nearest(net, la, ra, centre, joined[la]), nearest(net, lb, rb, centre, joined[lb])
            entry["reference_nets"] = [sorted({reference[r][1][i][0] for i in p}) for r, p in ((ra, pa), (rb, pb))]
            if not pa or not pb:
                return "no_reference"
            if len({n for nets in entry["reference_nets"] for n in nets}) > 1:
                return "reference_net_changes"
            if ra == rb and pa == pb and len(pa) == 1:
                return "same_reference"
            clock.charge_pairs(len(returns))
            joining = [(centre.distance(Point(drill["pos"])), kind, item["id"])
                       for i, (kind, item, _, drill) in enumerate(returns)
                       if pa <= reached(i, ra) and pb <= reached(i, rb)]
            if not joining:
                return "no_joining_barrel"
            entry["distance_mm"], kind, uid = min(joining)
            entry["barrel"] = {"kind": kind, "id": uid}
            return "joined"

        rows = []
        for item in items:
            for net in item["nets"]:
                clock.check()
                rows.append(measure(net, item["layer"], item["reference_layer"]))
        declared = defaultdict(list)
        for net, layer, ref_layer in covered:
            declared[(net, layer)].append(ref_layer)
        transitions = []
        for kind, item, selected, drill in _barrels(sides, listed):
            net, centre = item["net"], Point(drill["pos"])
            met, unmeasured, joined = [], [], {}  # joined: layer -> connected pieces of the net at the barrel
            for layer in (l for l in order if l in item["layers"] and l in own[net]):
                members, tree = own[net][layer]
                clock.charge_pairs(len(members))
                land = shapely.union_all([drill_shape(drill, tolerance), *polygons(selected.get(layer, []))])
                joined[layer] = set(tree.query(land, predicate="dwithin", distance=2 * tolerance).tolist())
                kinds = {identity["kind"] for (identity, _), hit in zip(
                    members, shapely.dwithin([p for _, p in members], land, 2 * tolerance))
                    if hit and identity["id"] != item["id"]}
                if "tracks" in kinds:
                    met.append(layer)
                elif kinds:
                    unmeasured.append(layer)
            base = {"kind": kind, "id": item["id"], "net": net, "pos": drill["pos"], "layers": met,
                    "reference_layers": None, "reference_nets": None, "distance_mm": None, "barrel": None,
                    "state": "unmeasured" if unmeasured else "single_layer", "unmeasured_layers": unmeasured}
            if len(met) < 2:
                transitions.append(base)
            for pair in combinations(met, 2):
                missing = [layer for layer in pair if (net, layer) not in declared]
                if missing:
                    transitions.append({**base, "layers": list(pair), "state": "needs_input",
                                        "undeclared_layers": missing})
                    continue
                for refs in product(*(declared[(net, layer)] for layer in pair)):
                    entry = {**base, "layers": list(pair), "reference_layers": list(refs)}
                    entry["state"] = join(entry, net, centre, joined)
                    transitions.append(entry)
        states = Counter(t["state"] for t in transitions)
        if states["needs_input"]:
            warnings.append(f"{states['needs_input']} layer transitions meet a layer without a declared reference "
                            "layer: not compared")
        unmeasured = len({t["id"] for t in transitions if t["unmeasured_layers"]})
        if unmeasured:
            warnings.append(f"{unmeasured} vias or plated pads meet copper of their net on a layer without a track "
                            "there: that layer change is not compared")
        return {"tolerance": tolerance, "fills": spec["fills"], "launch_mm": launch, "rows": rows,
                "transitions": transitions, "not_assessed": list(NOT_ASSESSED),
                "listing": [_row_line(r, launch) for r in rows] + [_transition_line(t) for t in transitions],
                "summary": {"rows": dict(Counter(r["state"] for r in rows)),
                            "rows_with_uncovered_centreline": sum(bool(r["spans"]) for r in rows),
                            "transitions": dict(states)}}
    return execute(VERSION, __file__, parameters, budgets, compute)


def _row_line(r, launch):
    head = (f"{r['net']} {r['layer']} over {r['reference_layer']} (reference copper "
            f"{100 * r['reference']['board_share']:.1f}% of board): ")
    left_out = "".join(f", {len(ids)} {kind.replace('_', ' ')} not measured"
                       for kind, ids in r["unmeasured"].items() if ids)
    if r["state"] == "no_tracks":
        return head + "no_tracks, nothing measured" + left_out
    return (head + f"{r['state']}, routed {r['routed_mm']:.4f} mm, uncovered {r['uncovered_mm']:.4f} mm in "
            f"{len(r['spans'])} spans, {r['beyond_launch_mm']:.4f} mm beyond {launch:g} mm of own vias, trace copper "
            f"not over reference {r['uncovered_copper_mm2']:.4f} mm2, reference pieces {len(r['pieces'])}{left_out}")


def _transition_line(t):
    out = f"{t['net']} {t['kind']} {t['id']} {' -> '.join(t['layers']) or 'no tracks'}: {t['state']}"
    if t["reference_layers"]:
        out += f", reference {' -> '.join(t['reference_layers'])}"
    if t["state"] == "joined":
        out += f", {t['distance_mm']:.4f} mm to {t['barrel']['kind']} {t['barrel']['id']}"
    if t["unmeasured_layers"]:
        out += f", copper without a track on {', '.join(t['unmeasured_layers'])} not compared"
    return out
