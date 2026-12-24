"""Solderable lands against holes, solder paste, mask webs and declared terminals, from plotted openings (diagnostic).

Public API (CLI: kai pcb lands):
  lands(run, geometry, section, *, selector="work", fills, refs=None, pads=None, below=None, out_dir=None,
        budgets=Budgets()) -> P1 result envelope, schema_version kai.pcb-lands-result/1

refs and pads ("U1.33" or a UUID) choose the pads, together; without both it is the whole board. section is the run
profile's `assembly` section, of which only `terminals` is read (pcb_assembly). below maps a measure to a limit.
Mask and paste openings come from KiCad (pcb_paste.extract), copper from the geometry in the fill state `fills`.

lands holds one row per chosen pad and outer face it has copper on. Its solderable land is the copper inside the mask
openings: the pad's own and all copper that touches it inside the same opening (a fill, a track, a via ring), up to
the board edge. land_mm2 leaves out the holes in it, except those of capped vias. A row has these values:
  hole_to_land   from the nearest hole that reaches the face to the solderable land
  hole_to_paste  from the nearest such hole to a paste opening on the pad
  mask_web       between the pad's opening and the next one. 0 with merged: true when the same opening shows copper or a
                 hole that is not part of the land. apart_mm is how far that is from the land, to twice the
                 tolerance_mm of hole_to_land. With a board minimum web the openings are KiCad's own plot, which
                 merges most openings that are closer but can leave a narrower web between round ones
The pad's own hole is no neighbour: it is left out of both hole values and named in own_hole. With holes inside the land
or under the paste the value is 0, `inside` lists them and `outside` is the nearest other one. A hole is `uncovered`
when a mask opening of this face reaches it (null: unknown), so a tented via has false. between names a via twice when
the land ends at the via's own ring. A value is
  measured  mm, tolerance_mm, layer, between (the two limiting objects) and points (where they are nearest)
  none      there is nothing to measure, with the reason
  unknown   something needed is missing or cannot be reproduced, with the reason
Curves are polygons inside the true shape: a true distance is at most tolerance_mm smaller.

size_mm of a hole is the board's: the finished hole. A plated hole is drilled wider by its plating, which the board
file does not state, so drilled_mm is null there.

terminals holds one row per declared terminal polygon and footprint: remaining_pct is the share of its area on the
solderable land of the pads it names, cut_by the holes that take some of it.

against compares a value with the caller's limit: below, within_tolerance (the limit lies in the tolerance) or
not_below. There is no other judgement. out_dir receives highlight.json for pcb_render: the limiting pair of the
smallest value of each measure, of the smallest one above 0 and of every value that is not not_below; summary.smallest
gives the windows to render.
The result is complete only when no value is unknown for missing input; undeclared terminals alone do not count.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import math
from types import SimpleNamespace
import time

import shapely
from shapely.geometry import MultiPolygon, Polygon, box
from shapely.ops import nearest_points
from shapely.strtree import STRtree

from . import pcb_io, pcb_paste
from .board_findings import to_board
from .pcb_assembly import EPS, HOLE_TOLERANCE, _board_file, _holes, validate_section
from .pcb_connectivity import _Find
from .pcb_contract import ContractError
from .pcb_path import WINDOW_MARGIN, Board
from .pcb_query import (COPPER_KINDS, FILL_STATES, KINDS, SIDE_LAYER, Budgets, check_budgets, execute, known, load,
                        names, number, polygons)
from .pcb_render import write_highlight
from .pcb_sensitive import _copper


VERSION = "kai.pcb-lands-result/1"
MEASURES = ("hole_to_land", "hole_to_paste", "mask_web", "terminal")  # terminal: percent, the others mm
CHORDS = 1.13  # KiCad rounds the number of chords (at least 8 a circle): copper is off by up to this times `tolerance`
NO_LAND = tuple(f"{why}: no solderable land" for why in (
    "no mask opening on the pad", "the mask opening of the pad lies outside the board edge"))
NOT_ASSESSED = (
    "fabrication tolerance: registration, etching, plating and stencil are not part of any value",
    "drilled size of plated holes: size_mm is the finished hole, the board file does not state the wider drill",
    "counterbores, countersinks and back drills: a hole counts with its drill size",
    "webs inside one mask opening, inner layers and pads without copper: not assessed",
    "solder volume, wicking and joint strength: not assessed")


def _state(state, reason):
    return {"state": state, "reason": reason}


def _rings(shape):
    return [[[round(x, 6), round(y, 6)] for x, y in ring.coords] for p in shapely.get_parts(shape)
            if p.geom_type == "Polygon" for ring in (p.exterior, *p.interiors)]


class _Face:
    """Plotted openings, copper and holes of one outer face."""

    def __init__(self, face, board, holes, plotted, outline):
        self.face, self.layer, self.board, self.clock = face, SIDE_LAYER[face], board, board.clock
        self.outline, self.tolerance = outline, CHORDS * board.tolerance
        self.copper = [(at["kind"], {"id": at["id"], "net": net}, shape) for net, at, shape in _copper(
            board.sides, [self.layer], board.tolerance, board.budgets)]
        self.copper_tree = STRtree([shape for *_, shape in self.copper])
        self.holes = [h for h in holes if self.layer in h["layers"]]
        self.capped = {uid for uid, via in plotted["vias"].items() if via["capped"]}
        self.vias, self.hole_tree = plotted["vias"], STRtree([h["shape"] for h in self.holes])
        self.paste = pcb_paste.shapes(plotted["openings"], face)
        self.paste_tree = STRtree([shape for _, shape in self.paste])
        mask = plotted["mask"]
        self.blocked = {name: [(u, box(*u["box"])) for u in source["unsupported"] if u["side"] == face]
                        for name, source in (("mask", mask), ("paste", plotted))}
        rows, plot = ([(o, p) for o, shape in pcb_paste.shapes(source, face) for p in shapely.get_parts(shape)
                       if p.area > EPS] for source in (mask["openings"], mask["plot"] or ()))
        opened = shapely.union_all([p for _, p in (rows if mask["plot"] is None else plot)])
        self.parts = [p for p in shapely.get_parts(opened) if p.area > EPS]  # what the plot leaves without mask
        self.part_tree, self.openings = STRtree(self.parts), defaultdict(list)
        for source in (rows, plot):
            named = set(self.openings)  # a plotted region stands for itself only when no measured item drew it
            for o, p in source:
                for i in self.part_tree.query(p.representative_point(), predicate="intersects").tolist():
                    if i not in named:
                        self.openings[i].append((o, p))
        shapes = [outline, *self.parts, *(h["shape"] for h in self.holes)]
        x0, y0, x1, y1 = shapely.total_bounds(shapes)
        self.span, self._exposed, self._lands, self._webs = math.hypot(x1 - x0, y1 - y0), {}, {}, {}

    def around(self, tree, shape, skip):
        """([indices of the tree's shapes that meet shape], (distance, index) of the nearest other one or None)."""
        reach = 1.0
        while True:
            hits = sorted((tree.geometries[i].distance(shape), i) for i in tree.query(
                shape, predicate="dwithin", distance=reach).tolist() if i not in skip)
            self.clock.charge_pairs(len(hits) + 1)
            beyond = next((hit for hit in hits if hit[0] > EPS), None)
            if beyond or reach > self.span:
                return [i for distance, i in hits if distance <= EPS], beyond
            reach *= 4

    def name(self, kind, item):
        """Identity of a copper item or an opening in a result."""
        for pads in (self.board.sides["pads"], self.board.sides["non_copper_pads"]):
            if found := pads.get(item["id"].lower()):
                pad = found[0]
                return {"kind": kind, "id": pad["id"], "ref": self.board.refs.get(pad["footprint"].lower()),
                        "number": pad["number"], "net": pad["net"]}
        return {"kind": kind, **{k: item[k] for k in ("id", "net") if k in item}}

    def exposed(self, i):
        """The copper inside opening i, grouped by contact: [[(kind, item, polygon)]]."""
        if i not in self._exposed:
            near = self.copper_tree.query(self.parts[i], predicate="intersects").tolist()
            self.clock.charge_pairs(len(near) + 1)
            bits = [(kind, item, p) for kind, item, shape in (self.copper[k] for k in near)
                    for p in shapely.get_parts(shape.intersection(self.parts[i])) if p.area > EPS]
            find, tree, groups = _Find(), STRtree([p for *_, p in bits]), defaultdict(list)
            for a, bit in enumerate(bits):
                hits = tree.query(bit[2], predicate="dwithin", distance=2 * self.board.tolerance).tolist()
                self.clock.charge_pairs(len(hits))
                for b in hits:
                    find.join(a, b)
            for a, bit in enumerate(bits):
                groups[find.root(a)].append(bit)
            self._exposed[i] = list(groups.values())
        return self._exposed[i]

    def land(self, uid):
        """One pad here: copper, openings (indices), pieces of its solderable land, shape (their union up to the board
        edge), solid (shape without its open holes) and `unknown`, the reason when an opening cannot be reproduced."""
        if uid not in self._lands:
            copper = shapely.union_all(polygons(self.board.sides["pads"][uid][1].get(self.layer, [])))
            parts = sorted(self.part_tree.query(copper, predicate="intersects").tolist())
            pieces = [bit for i in parts for group in self.exposed(i)
                      if any(item["id"].lower() == uid for _, item, _ in group) for bit in group]
            shape = shapely.union_all([p for *_, p in pieces])
            if not self.outline.covers(shape):
                shape = shape.intersection(self.outline)
            self._lands[uid] = SimpleNamespace(
                uid=uid, copper=copper, parts=parts, pieces=pieces, shape=shape, solid=self.without_holes(shape),
                ids={item["id"].lower() for _, item, _ in pieces},
                unknown=self.missing("mask", [copper, *(self.parts[i] for i in parts)]))
        return self._lands[uid]

    def without_holes(self, shape):
        cut = [h["shape"] for h in self.cutting(shape)]
        return shape.difference(shapely.union_all(cut)) if cut else shape

    def cutting(self, shape):
        """The holes that take area from a land; copper closes a capped via."""
        hits = self.hole_tree.query(shape, predicate="intersects").tolist()
        return [self.holes[k] for k in sorted(hits) if self.holes[k]["id"].lower() not in self.capped]

    def missing(self, what, shapes, reach=0.0):
        """Why a value is unknown: an item KiCad plots but kai cannot reproduce lies within reach of the shapes."""
        found = [f"{u['id']}: {u['reason']}" for u, area in self.blocked[what]
                 if any(area.distance(shape) <= reach for shape in shapes)]
        return "; ".join(found) or None

    def hole(self, hole):
        uncovered = bool(self.part_tree.query(hole["shape"], predicate="intersects").size) or (
            None if self.missing("mask", [hole["shape"]]) else False)
        return {**pcb_paste.hole_row(hole), "drilled_mm": None if hole["plated"] else hole["size_mm"],
                "uncovered": uncovered, **self.vias.get(hole["id"].lower(), {})}

    def hole_value(self, uid, pieces, shape, tolerance):
        """Distance of the nearest hole, other than the pad's own, to a land or its paste ([(name, polygon)])."""
        own = {k for k, hole in enumerate(self.holes) if hole["id"].lower() == uid}
        inside, beyond = self.around(self.hole_tree, shape, own)
        if not inside and beyond is None:
            return _state("none", f"no other hole reaches {self.layer}")

        def measured(distance, k):
            hole = self.holes[k]
            entry, piece = min(pieces, key=lambda p: (round(hole["shape"].distance(p[1]), 6), p[0]["id"].lower() != uid,
                                                      p[0]["id"]))
            common = hole["shape"].intersection(piece)
            points = nearest_points(hole["shape"], piece) if common.is_empty else [common.representative_point()] * 2
            return {"state": "measured", "mm": distance, "tolerance_mm": tolerance, "layer": self.layer,
                    "between": [self.hole(hole), entry], "points": [[p.x, p.y] for p in points],
                    "_draw": [hole["shape"], shape]}
        if not inside:
            return measured(*beyond)
        area = {k: self.holes[k]["shape"].intersection(shape).area for k in inside}
        inside.sort(key=lambda k: (-area[k], self.holes[k]["id"]))
        outside = measured(*beyond) if beyond else None
        if outside:
            del outside["_draw"]
        return {**measured(0.0, inside[0]), "outside": outside,
                "inside": [{**self.hole(self.holes[k]), "mm2": area[k]} for k in inside]}

    def paste_value(self, uid, land):
        if reason := self.missing("paste", [land.copper]):
            return _state("unknown", reason)
        near = self.paste_tree.query(land.copper, predicate="intersects").tolist()
        printed = pcb_paste.over([self.paste[k] for k in sorted(near)], land.copper)
        if not printed:
            return _state("none", "no paste opening on the pad")
        pieces = [(self.name("paste " + o["kind"], {"id": o["id"]}), shape) for o, shape in printed]
        return self.hole_value(uid, pieces, shapely.union_all([shape for _, shape in printed]),
                               max(o["tolerance_mm"] for o, _ in printed) + HOLE_TOLERANCE)

    def web_value(self, land):
        """The smallest web around the openings of a land."""
        found = [value for i in land.parts for value in [self.merged(i, land) or self.web(i)] if value]
        reach = min((v["mm"] for v in found), default=self.span)
        if reason := self.missing("mask", [self.parts[i] for i in land.parts], reach):
            return _state("unknown", reason)
        if not found:
            return _state("none", "no other mask opening on this face")
        return dict(min(found, key=lambda v: v["mm"]))

    def merged(self, i, land):
        """The nearest copper or hole in opening i that is not part of the land: no mask lies between them."""
        others = [(self.name(kind, item), p) for group in self.exposed(i)
                  if all(item["id"].lower() != land.uid for _, item, _ in group) for kind, item, p in group]
        others += [(self.hole(self.holes[k]), self.holes[k]["shape"]) for k in self.hole_tree.query(
            self.parts[i], predicate="intersects").tolist() if self.holes[k]["id"].lower() not in land.ids]
        if not others:
            return None
        self.clock.charge_pairs(len(others))
        apart, _, entry, shape = min(((p.distance(land.shape), entry["id"], entry, p) for entry, p in others),
                                     key=lambda row: row[:2])
        return {"state": "measured", "mm": 0.0, "tolerance_mm": 0.0, "layer": self.layer, "merged": True,
                "apart_mm": apart, "between": [self.name("pads", self.board.item(land.uid)), entry],
                "points": [[p.x, p.y] for p in nearest_points(land.shape, shape)], "_draw": [self.parts[i]]}

    def web(self, i):
        """The mask between opening i and the nearest other one; None when there is no other."""
        if i not in self._webs:
            touching, beyond = self.around(self.part_tree, self.parts[i], {i})
            self._webs[i] = None
            if touching or beyond:
                distance, k = (0.0, touching[0]) if touching else beyond
                b, there = min(self.openings[k], key=lambda row: (row[1].distance(self.parts[i]), row[0]["id"]))
                a, here = min(self.openings[i], key=lambda row: (row[1].distance(there), row[0]["id"]))
                self._webs[i] = {
                    "state": "measured", "mm": distance, "tolerance_mm": a["tolerance_mm"] + b["tolerance_mm"],
                    "layer": self.layer, "between": [self.name("mask " + o["kind"], {"id": o["id"]}) for o in (a, b)],
                    "points": [[p.x, p.y] for p in nearest_points(self.parts[i], self.parts[k])],
                    "_draw": [self.parts[i], self.parts[k]]}
        return self._webs[i]

    def row(self, uid):
        """The row of one pad; None when it has no copper on this face."""
        land = self.land(uid)
        if land.copper.area <= EPS:
            return None
        self.clock.check()
        own = next((h for h in self.holes if h["id"].lower() == uid), None)
        out = {"pad": self.board.pad(uid), "face": self.face, "layer": self.layer, "copper_mm2": land.copper.area,
               "land_mm2": land.solid.area, "land_with": sorted(land.ids - {uid}), "own_hole": own and self.hole(own)}
        if land.unknown:
            out["land_mm2"] = None
            values = [_state("unknown", land.unknown)] * 2
        elif land.shape.area <= EPS:
            values = [_state("none", NO_LAND[bool(land.pieces)])] * 2
        else:
            tolerance = max(self.tolerance, *(o["tolerance_mm"] for i in land.parts for o, _ in self.openings[i]))
            values = [self.hole_value(uid, [(self.name(kind, item), p) for kind, item, p in land.pieces], land.shape,
                                      tolerance + HOLE_TOLERANCE), self.web_value(land)]
        out.update(hole_to_land=values[0], hole_to_paste=self.paste_value(uid, land), mask_web=values[1])
        return out

    def terminal(self, polygon, uids):
        """Fields of a declared terminal over the lands of the pads it names."""
        lands = [self.land(uid) for uid in uids]
        if reason := "; ".join(sorted({land.unknown for land in lands if land.unknown})):
            return _state("unknown", reason)
        exposed = shapely.union_all([land.shape for land in lands]).intersection(polygon)
        rest = self.without_holes(exposed)
        cut = [(h, h["shape"].intersection(exposed).area) for h in self.cutting(exposed)]
        openings = [o["tolerance_mm"] for land in lands for i in land.parts for o, _ in self.openings[i]]
        return {"state": "measured", "terminal_mm2": polygon.area, "overlap_mm2": rest.area,
                "pad_copper_mm2": shapely.union_all([land.copper for land in lands]).intersection(polygon).area,
                "remaining_pct": 100 * rest.area / polygon.area,
                "tolerance_pct": 100 * max([self.tolerance, *openings]) * rest.length / polygon.area,
                "cut_by": [{**self.hole(h), "mm2": area} for h, area in cut if area > EPS],
                "_draw": [polygon, *(land.shape for land in lands)]}


def _chosen(board, refs, pads):
    """Lower-case UUIDs of the chosen copper pads; every one without a choice."""
    if refs is None and pads is None:
        return set(board.sides["pads"])
    known(refs, set(board.refs.values()), "refs")
    at = {uid: (board.refs.get(item["footprint"].lower()), item["number"])
          for uid, (item, _) in board.sides["pads"].items()}
    out = {uid for uid, (ref, _) in at.items() if ref in (refs or ())}
    for text in pads or ():
        ref, dot, number_ = text.partition(".")
        found = {uid for uid in at if (at[uid] == (ref, number_) if dot else uid == text.lower())}
        if not found:
            raise ContractError("/parameters/pads", f"no copper pad {text!r} (expected REF.NUMBER or a full UUID)")
        out |= found
    return out


def _terminals(entries, g, board, faces, forms, chosen):
    """One row per declared terminal and footprint it applies to; an entry by ref wins over one by footprint name."""
    rows, used = [], {}
    for entry in sorted(entries, key=lambda e: "ref" in e):
        by = "ref" if "ref" in entry else "footprint"
        owners = [fp for fp in g["footprints"]
                  if (fp["ref"] if by == "ref" else forms[fp["id"].lower()]["fpid"]) == entry[by]]
        used.update({(fp["ref"], fp["id"], entry["name"]): (fp, entry) for fp in owners})
        if not owners:
            rows.append({"name": entry["name"], "ref": entry.get("ref"), "id": None, "pad": entry["pad"],
                         **_state("unknown", f"no footprint {entry[by]} on this board")})
    for _, (fp, entry) in sorted(used.items(), key=lambda row: row[0]):
        face = fp["side"] if entry["side"] == "same" else "B" if fp["side"] == "F" else "F"
        uids = sorted(uid for uid, (item, _) in board.sides["pads"].items()
                      if item["footprint"].lower() == fp["id"].lower() and item["number"] == entry["pad"])
        if uids and not chosen & set(uids):
            continue
        points = [to_board(p, fp["pos"], fp["rotation"], fp["side"] == "B") for p in entry["polygon"]]
        row = {"name": entry["name"], "ref": fp["ref"], "id": fp["id"], "pad": entry["pad"], "pads": uids, "face": face,
               "layer": SIDE_LAYER[face], "polygon": points, "basis": entry["basis"]}
        here = [uid for uid in uids if faces[face].land(uid).copper.area > EPS]
        if forms[fp["id"].lower()]["dnp"]:
            row["state"] = "not_fitted"
        elif not here:
            row.update(_state("unknown", f"{fp['ref']} has no pad {entry['pad']!r} with copper on {row['layer']}"))
        else:
            row.update(faces[face].terminal(Polygon(points), here))
        rows.append(row)
    return rows


def _against(value, limit):
    """Compare a measured value with the caller's limit."""
    size, tolerance = (value[k] for k in (
        ("mm", "tolerance_mm") if "mm" in value else ("remaining_pct", "tolerance_pct")))
    return {"limit": limit, "result": "below" if size < limit - EPS else
            "within_tolerance" if size - tolerance < limit - EPS else "not_below"}


def _brief(owner, value):
    """A value in the summary, with the window that shows its limiting pair."""
    (x0, x1), (y0, y1) = ((min(axis), max(axis)) for axis in zip(*(value.get("points") or value["polygon"])))
    window = x0 - WINDOW_MARGIN, y0 - WINDOW_MARGIN, x1 + WINDOW_MARGIN, y1 + WINDOW_MARGIN
    return {**{k: value[k] for k in ("mm", "remaining_pct", "layer") if k in value}, "pad": _pad(owner),
            "window": [round(v, 4) for v in window]}


def lands(run, geometry, section, *, selector="work", fills, refs=None, pads=None, below=None, out_dir=None,
          budgets=Budgets()) -> dict:
    """Measure the chosen lands of one board (module docstring); diagnostic only."""
    if fills not in FILL_STATES:
        raise ContractError("/parameters/fills", "expected 'saved' or 'refilled'")
    entries = validate_section(section or {}).get("terminals", [])
    refs, pads, below = names(refs, "refs"), names(pads, "pads"), below or {}
    if set(below) - set(MEASURES):
        raise ContractError("/parameters/below", "expected limits for " + ", ".join(MEASURES))
    for measure, limit in below.items():
        number(limit, "below/" + measure)
    parameters = {"board": selector, "fills": fills, "refs": refs, "pads": pads, "below": below, "terminals": entries,
                  "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        g = load(geometry, "geometry", (*COPPER_KINDS, "outline"), hashes, budgets)
        inputs = g["provenance"]["input_hashes"]
        path = pcb_io.resolve_board(run, selector, expected_hashes=inputs)
        board = Board(g, fills, clock, budgets)
        chosen = _chosen(board, refs, pads)
        plotted = pcb_paste.extract(run, path, inputs, clock.deadline - time.perf_counter(), at="/board")
        holes, outline = _holes(g, board.sides, board.refs), MultiPolygon(polygons(g["outline"]))
        shapely.prepare(outline)
        faces = {face: _Face(face, board, holes, plotted, outline) for face in SIDE_LAYER}
        rows = [row for uid in sorted(chosen, key=lambda u: (
            board.pad(u)["ref"] or "", board.pad(u)["number"], u)) for face in faces.values() if (row := face.row(uid))]
        if not rows:
            raise ContractError("/parameters", "the chosen pads have no copper on an outer layer")
        terminals = _terminals(entries, g, board, faces, _board_file(path)[0] if entries else {}, chosen)
        values = [(measure, row["pad"], row[measure]) for row in rows for measure in MEASURES[:3]]
        values += [("terminal", row, row) for row in terminals]
        measured, marked, counts = defaultdict(list), [], {measure: Counter() for measure in below}
        for measure, owner, value in values:
            if value["state"] != "measured":
                continue
            measured[measure].append((value.get("mm", value.get("remaining_pct")), owner, value))
            if measure in below:
                value["against"] = _against(value, below[measure])
                counts[measure][value["against"]["result"]] += 1
                if value["against"]["result"] != "not_below":
                    marked.append((measure, owner, value))
        first, smallest, listing = [], {}, []
        for measure, found in measured.items():
            found.sort(key=lambda row: row[0])
            zero = sum(not size for size, *_ in found)
            picks = [(measure, *row[1:]) for row in (found[0], *(found[zero:zero + 1] if zero else ()))]
            first += picks
            smallest[measure] = _brief(*picks[0][1:])
            if zero:
                smallest[measure].update(zero=zero, above_zero=_brief(*picks[1][1:]) if picks[1:] else None)
            if measure != "terminal":  # terminals are all listed
                listing += [f"smallest {text}{_line(*pick)}" for text, pick in zip(("", "above 0: "), picks)]
        unknown = [(measure, owner, value["reason"]) for measure, owner, value in values if value["state"] == "unknown"]
        listing += [f"{value['against']['result']} {value['against']['limit']:g}: {_line(measure, owner, value)}"
                    for measure, owner, value in marked]
        listing += [_line("terminal", row, row) for row in terminals if row["state"] == "measured"
                    and row.get("against", {}).get("result", "not_below") == "not_below"]
        listing += [f"unknown {measure} of {_pad(owner)}: {reason}" for measure, owner, reason in unknown]
        bare = [row for row in rows if row["hole_to_land"].get("reason") in NO_LAND]
        listing += [f"{_pad(row['pad'])} on {row['layer']}: {row['hole_to_land']['reason']}" for row in bare]
        if not terminals:
            listing.append("terminal overlap unknown: the run profile declares no assembly.terminals for these pads")
        data = {"tolerance": board.tolerance, "fills": fills, "mask_min_width_mm": plotted["mask"]["min_width_mm"],
                "lands": rows, "terminals": terminals, "listing": listing, "not_assessed": list(NOT_ASSESSED),
                "summary": {"lands": len(rows), "unknown": len(unknown), "without_solderable_land": len(bare),
                            "without_outer_copper": len(chosen - {row["pad"]["id"].lower() for row in rows}),
                            "against": {m: dict(c) for m, c in counts.items()},
                            "terminals": dict(Counter(row["state"] for row in terminals)) or "unknown: none declared",
                            "smallest": smallest}}
        if out_dir is not None:
            drawn = _highlight([*first, *marked], {item["id"].lower() for kind in KINDS for item in g[kind]})
            data["files"] = [write_highlight(out_dir, drawn)] if drawn["polylines"] else []
        for *_, value in values:
            value.pop("_draw", None)
        needs.extend(f"{measure} of {_pad(owner)}: {reason}" for measure, owner, reason in unknown)
        return data
    needs = []
    result = execute(VERSION, __file__, parameters, budgets, compute)
    if result["ok"] and needs:
        result.update(ok=False, completeness="incomplete", partial=result["data"], data=None,
                      errors=[{"path": "/data", "reason": reason} for reason in dict.fromkeys(needs)])
    return result


def _highlight(entries, drawable):
    """The limiting pairs for pcb_render: the outlines that were measured and the line between the nearest points."""
    ids, lines, labels = set(), [], []
    for measure, _, value in entries:
        ids |= {o["id"] for o in value.get("between", ()) if o["id"].lower() in drawable} | set(value.get("pads", ()))
        text = f"{measure} " + (f"{value['mm']:.4f} mm" if "mm" in value else f"{value['remaining_pct']:.2f} %")
        rings = [ring for shape in value["_draw"] for ring in _rings(shape)]
        a, b = value.get("points", (None, None))
        rings += [[a, b]] if a != b else []
        lines += rings
        labels += [text] * len(rings)
    return {"ids": sorted(ids), "polylines": lines, "labels": labels}


def _pad(owner):
    return f"{owner['ref']}.{owner.get('number', owner.get('pad')) or '-'}"


def _object(entry):
    where = f" {entry['ref']}.{entry['number'] or '-'}" if entry.get("ref") else ""
    hole = "" if "size_mm" not in entry else (" hole" if entry["plated"] else " non-plated hole")
    return f"{entry['kind']}{hole}{where} {entry['id']}"


def _line(measure, owner, value):
    if measure == "terminal":
        cut = "".join(f", {_object(h)} takes {h['mm2']:.4f}" for h in value["cut_by"])
        return (f"terminal {value['name']!r} of {_pad(owner)} on {value['layer']}: {value['remaining_pct']:.2f} % "
                f"(tolerance {value['tolerance_pct']:.2f}) of {value['terminal_mm2']:.4f} mm2 on the solderable land"
                + cut)
    (x, y), (a, b) = value["points"][0], value["between"]
    extra = ""
    if value.get("merged"):
        extra = f", one opening, {value['apart_mm']:.4f} mm apart"
    elif value.get("inside"):
        near = value["outside"]
        extra = f", {len(value['inside'])} inside" + (
            f", nearest outside {near['mm']:.4f} mm ({_object(near['between'][0])})" if near else "")
    return (f"{measure} of {_pad(owner)}: {value['mm']:.4f} mm on {value['layer']} at ({x:.4f}, {y:.4f}), "
            f"{_object(a)} to {'its own ring' if a['id'] == b['id'] else _object(b)}{extra}")
