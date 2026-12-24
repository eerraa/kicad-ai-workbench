"""What a changed board gives up without any DRC run noticing: rule areas (keepouts) that restrict less, and pad
lands that lose copper to the board edge, a cutout or another item's hole.

DRC judges a board against the restrictions the board itself carries, so a restriction taken away leaves nothing to
report, and a project rule may silence the edge check for whole footprints. These functions compare two board facts
(kicad_ops.collect_facts) and name each such change; whether it is acceptable is the user's decision.
Areas are nominal KiCad polygon areas: they say nothing about solder joints, strength or fabrication tolerance.
"""
from __future__ import annotations

import math
from collections import defaultdict

FORBIDS = {"no_tracks": "tracks", "no_vias": "vias", "no_pads": "pads", "no_zone_fills": "copper pour",
           "no_footprints": "footprints"}
AREA_EPS_MM2 = 1e-4
# Areas of one land closer than this share are equal: its outline is a polygon that changes a little when it turns.
LAND_REL_TOL = 1e-3
# Outlines closer than this (mm) are the same shape: a turned footprint rounds its vertices to the nm.
SHAPE_TOL_MM = 1e-5


# --------------------------------------------------------------------------
# rule areas
# --------------------------------------------------------------------------

def rule_areas(facts: dict) -> list[dict]:
    """Every rule area with its owner footprint (None: the board's own)."""
    owned = [dict(z, owner=f) for f in facts["footprints"] for z in f.get("zones", ()) if z["keepout"]]
    return [dict(z, owner=None) for z in facts["zones"] if z["keepout"]] + owned


def area_label(area: dict) -> str:
    name = f"'{area['name']}'" if area["name"] else "(unnamed)"
    return f"rule area {name} [{area['id'][:8]}] of " + (area["owner"]["ref"] if area["owner"] else "the board")


def forbidden(area: dict) -> list[str]:
    return [word for flag, word in FORBIDS.items() if (area.get("rules") or {}).get(flag)]


def area_summary(area: dict) -> str:
    return f"{area_label(area)} on {', '.join(area['layers']) or 'no copper layer'}: no {', '.join(forbidden(area))}"


def _named_alike(base: dict, cand: dict) -> dict:
    """`base` with the layer names of `cand`: a layer with a new user name is still the same layer. A layer `cand`
    does not have gets a name `cand` does not use."""
    if "copper_ids" not in base or "copper_ids" not in cand:
        return base
    now = dict(zip(cand["copper_ids"], cand["copper_layers"]))
    names = {old: now.get(i) or (i if i not in cand["copper_layers"] else f"{i} (removed)")
             for i, old in zip(base["copper_ids"], base["copper_layers"])}
    if all(old == name for old, name in names.items()):
        return base

    def zones(rows):
        return [{**z, "layers": [names.get(x, x) for x in z["layers"]]} for z in rows]

    def pad(p):
        return {**p, "land": [{**x, "layer": names.get(x["layer"], x["layer"])} for x in p["land"]]} if p.get(
            "land") else p
    return {**base, "copper_layers": [names[x] for x in base["copper_layers"]], "zones": zones(base["zones"]),
            "footprints": [{**f, "layer": names.get(f["layer"], f["layer"]), "zones": zones(f.get("zones", ())),
                            "pads": [pad(p) for p in f["pads"]]} for f in base["footprints"]]}


def _region(polygons):
    """Shapely region of [[outer ring, hole, ...], ...]; None when the facts carry no outline."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    if polygons is None:
        return None
    return unary_union([Polygon(rings[0], rings[1:]).buffer(0) for rings in polygons])


def _flipped(facts: dict, fp: dict) -> bool:
    return fp["layer"] != facts["copper_layers"][0]


def _across(facts: dict, layers, flip: bool) -> list[str]:
    """Copper layers as seen from the other board side when `flip`."""
    order = facts["copper_layers"]
    return [order[len(order) - 1 - order.index(layer)] for layer in layers] if flip else list(layers)


def _own_layers(facts: dict, area: dict) -> list[str]:
    """Layers in the owner's own frame, so that turning the part over changes nothing."""
    return sorted(_across(facts, area["layers"], area["owner"] is not None and _flipped(facts, area["owner"])))


def _same_shape(a: dict, b: dict) -> bool:
    key = "outline_local" if a["owner"] else "outline"
    ra, rb = _region(a.get(key)), _region(b.get(key))
    if ra is None or rb is None:
        return a["outline_sha1"] == b["outline_sha1"]
    if ra.is_empty or rb.is_empty:
        return ra.is_empty and rb.is_empty
    return ra.boundary.hausdorff_distance(rb.boundary) <= SHAPE_TOL_MM


def to_board(point, pos, rotation: float, flipped: bool) -> list:
    """Board position of a point in a footprint's own frame (its origin, unrotated, seen from its front, y down)."""
    turn = math.radians(rotation)
    cos, sin = math.cos(turn), math.sin(turn)
    x, y = point[0], -point[1] if flipped else point[1]
    return [pos[0] + y * sin + x * cos, pos[1] + y * cos - x * sin]


def _carried(base: dict, cand: dict, area: dict, owner: dict | None) -> tuple:
    """(region, layers) `area` of `base` would restrict on `cand`: where it was, or with its owner moved along.
    A copper layer `cand` no longer has cannot be restricted there."""
    if owner is None:
        return _region(area.get("outline")), [x for x in area["layers"] if x in cand["copper_layers"]]
    flip = _flipped(cand, owner)
    local = area.get("outline_local")
    region = None if local is None else _region([
        [[to_board(p, owner["pos"], owner["rot"], flip) for p in ring] for ring in rings] for rings in local])
    layers = _across(base, _own_layers(base, area), flip)
    return region, [x for x in layers if x in cand["copper_layers"]]


def _pair(base: dict, cand: dict, old: list[dict], new: list[dict]) -> tuple[list, list, list]:
    """(pairs, removed, added): by the KIIDs of owner and area, by the area's KIID where that is unique, then areas
    drawn again with the same owner, name, layers and shape. Copied footprints can share the KIIDs of their areas, so
    the last two never take an area from a component that is on both boards."""
    pairs, gone, fresh = [], list(old), list(new)
    before, after = ({f["id"] for f in facts["footprints"]} for facts in (base, cand))

    def owner(a):
        return (a["owner"] or {}).get("id")
    for key, free in ((lambda a: (owner(a), a["id"]), False), (lambda a: a["id"], True)):
        left, right = defaultdict(list), defaultdict(list)
        for side, areas, kept in ((left, gone, after), (right, fresh, before)):
            for a in areas:
                if not free or owner(a) not in kept:
                    side[key(a)].append(a)
        same = [(left[k][0], right[k][0]) for k in left if len(left[k]) == 1 == len(right.get(k, ()))]
        pairs += same
        gone = [a for a in gone if not any(a is x for x, _ in same)]
        fresh = [b for b in fresh if not any(b is x for _, x in same)]

    def twin(a, b):
        if owner(a) != owner(b) and (owner(a) in after or owner(b) in before):
            return False
        return ((a["owner"] or {}).get("ref") == (b["owner"] or {}).get("ref") and a["name"] == b["name"]
                and _own_layers(base, a) == _own_layers(cand, b) and _same_shape(a, b))
    for exact in (True, False):
        for a in list(gone):
            found = [b for b in fresh if twin(a, b) and (not exact or a["rules"] == b["rules"])]
            if found and (exact or len(found) == 1):
                pairs.append((a, found[0]))
                gone.remove(a)
                fresh.remove(found[0])
    return pairs, gone, fresh


def _lost(cand: dict, area: dict, region, layers: list[str], new: list[dict]) -> list[dict]:
    """What `area` forbade in `region` that no rule area of `cand` forbids there: {forbids, layer, area_mm2, region}
    (area None: the facts carry no outline to measure)."""
    from shapely.ops import unary_union
    out = []
    for flag, word in FORBIDS.items():
        if not (area.get("rules") or {}).get(flag):
            continue
        for layer in layers:
            cover = [b for b in new if (b.get("rules") or {}).get(flag) and layer in b["layers"]]
            if region is None or any(b.get("outline") is None for b in cover):
                out.append({"forbids": word, "layer": layer, "area_mm2": None, "region": None})
                continue
            left = region.difference(unary_union([_region(b["outline"]) for b in cover])) if cover else region
            if left.area > AREA_EPS_MM2:
                out.append({"forbids": word, "layer": layer, "area_mm2": round(left.area, 4), "region": left})
    return out


def _now_there(cand: dict, lost: list[dict]) -> list[str]:
    """Tracks, vias and pads (by their centre) of `cand` in the regions that no longer forbid them."""
    from shapely.geometry import LineString, Point
    found = {}
    for gap in lost:
        if gap["region"] is None:
            continue
        if gap["forbids"] == "vias":
            for v in cand["vias"]:
                if gap["layer"] in v["layers"] and Point(v["pos"]).buffer((v["width"] or 0) / 2).intersects(
                        gap["region"]):
                    found[f"via {v['net'] or '<no net>'} at ({v['pos'][0]:g}, {v['pos'][1]:g})"] = None
        elif gap["forbids"] == "tracks":
            for t in cand["tracks"]:
                points = [t["start"], *([t["mid"]] if t.get("mid") else []), t["end"]]
                if t["layer"] == gap["layer"] and LineString(points).buffer(t["width"] / 2).intersects(gap["region"]):
                    found[f"track {t['net'] or '<no net>'} from ({t['start'][0]:g}, {t['start'][1]:g})"] = None
        elif gap["forbids"] == "pads":
            for f in cand["footprints"]:
                for p in f["pads"]:
                    if gap["layer"] in p["layers"] and gap["region"].contains(Point(p["pos"])):
                        found[f"pad {f['ref']}.{p['number'] or '(unnumbered)'}"] = None
    return list(found)


def _lost_text(lost: list[dict]) -> str:
    groups = defaultdict(list)
    for gap in lost:
        groups[gap["forbids"]].append((gap["layer"], gap["area_mm2"]))
    same = defaultdict(list)
    for word, places in groups.items():
        same[tuple(places)].append(word)
    return "; ".join(
        f"{', '.join(words)} no longer forbidden on "
        + ", ".join(f"{layer} ({'area unknown' if mm2 is None else f'{mm2:g} mm2'})" for layer, mm2 in places)
        for places, words in same.items())


def rule_area_changes(base: dict, cand: dict) -> dict:
    """Rule areas of `cand` against `base`: {relaxed, changed, added, removed_with_owner}.

    An area is relaxed when something it forbade is forbidden there by no rule area any more: a flag cleared, a
    layer or part of its outline lost, the area moved away or deleted. The area of a component is judged in the
    component's frame, so moving, turning or flipping the component changes nothing here. `changed` areas gave up
    nothing (tightened, renamed, or another area covers what they lost). An area that left with its component is only
    listed. Custom rules can name an area (A.insideArea); `name_lost` gives the name when part of where the area was
    lies in no area of that name any more.
    """
    from shapely.ops import unary_union
    base = _named_alike(base, cand)
    old, new = rule_areas(base), rule_areas(cand)
    out = {"relaxed": [], "changed": [], "added": [], "removed_with_owner": []}
    if not old and not new:
        return out
    fps, refs = {f["id"]: f for f in cand["footprints"]}, defaultdict(list)
    for f in cand["footprints"]:
        refs[f["ref"]].append(f)
    pairs, gone, fresh = _pair(base, cand, old, new)

    def name_lost(area, now, region, layers):
        if not area["name"] or now and now["name"] == area["name"]:
            return None
        same = [b for b in new if b["name"] == area["name"]]
        if (region is None or not same or not area["layers"]  # the facts name copper layers only
                or any(b.get("outline") is None for b in same)):
            return area["name"]
        for layer in layers:
            cover = [_region(b["outline"]) for b in same if layer in b["layers"]]
            if region.difference(unary_union(cover)).area > AREA_EPS_MM2:
                return area["name"]
        return None

    def entry(area, now, region, layers):
        lost = _lost(cand, area, region, layers, new)
        there = _now_there(cand, lost)
        rec = {"id": area["id"], "area": area_label(area), "before": area_summary(area),
               "after": area_summary(now) if now else None,
               "lost": [{k: v for k, v in gap.items() if k != "region"} for gap in lost], "now_there": there,
               "name_lost": name_lost(area, now, region, layers)}
        if lost:
            rec["text"] = (f"{area_label(area)} {'restricts less' if now else 'was removed'}: {_lost_text(lost)}"
                           + (f"; now there: {', '.join(there[:5])}"
                              + (f" and {len(there) - 5} more" if len(there) > 5 else "") if there else ""))
        return rec

    for a, b in pairs:
        if (a["rules"] == b["rules"] and a["name"] == b["name"] and _own_layers(base, a) == _own_layers(cand, b)
                and (a["owner"] is None) == (b["owner"] is None) and _same_shape(a, b)):
            continue
        rec = entry(a, b, *_carried(base, cand, a, b["owner"] if a["owner"] else None))
        out["relaxed" if rec["lost"] else "changed"].append(rec)
    for a in gone:
        owner = None
        if a["owner"]:
            named = refs[a["owner"]["ref"]]
            owner = fps.get(a["owner"]["id"]) or (named[0] if len(named) == 1 else None)
            if owner is None and not named:
                out["removed_with_owner"].append(entry(a, None, None, []))
                continue
        if a["owner"] and owner is None:  # several components of that name: which one took over is unknown
            rec = entry(a, None, None, [x for x in a["layers"] if x in cand["copper_layers"]])
        else:
            rec = entry(a, None, *_carried(base, cand, a, owner))
        out["relaxed" if rec["lost"] else "changed"].append(rec)
    out["added"] = [area_summary(b) for b in fresh]
    return out


# --------------------------------------------------------------------------
# pad lands
# --------------------------------------------------------------------------

def pad_label(fp: dict, pad: dict) -> str:
    return f"{fp['ref']}.{pad['number']}" if pad["number"] else f"{fp['ref']} (unnumbered {pad.get('type', 'pad')})"


def _land(facts: dict, fp: dict, pad: dict, land: dict) -> dict:
    lost = land["edge_lost_mm2"] + land["npth_lost_mm2"]
    kept = land["retained_mm2"]
    fragments = land.get("fragments") or []
    return {"id": pad["id"], "pad": pad_label(fp, pad), "layer": land["layer"], "net": pad["net"],
            "shape": pad.get("shape"), "size": pad.get("size"),
            "nominal_mm2": land["nominal_mm2"], "retained_mm2": kept, "lost_mm2": round(lost, 6),
            "edge_lost_mm2": land["edge_lost_mm2"], "npth_lost_mm2": land["npth_lost_mm2"],
            "retained_pct": round(100 * kept / land["nominal_mm2"], 3),
            "cutters": [c for c in land["cutters"] if not c["plated"]],
            "fragments": len(fragments), "fragments_without_copper": sum(1 for f in fragments if not f["contacts"])}


def pads_outside(facts: dict) -> list:
    """Pads whose centre lies off the board, unplated mechanical holes included; lands the edge only cuts are
    cut_lands'."""
    return [f"{f['ref']}:{p['number'] or '(' + p.get('type', 'unnumbered') + ')'}" for f in facts["footprints"]
            for p in f["pads"] if p.get("inside_outline") is False]


def _has_lands(pad: dict) -> bool:
    return bool(pad["number"]) and pad.get("type") != "np_thru_hole"


def lands_checked(facts: dict) -> int:
    """Numbered pads with a copper layer: those whose lands `numbered` and `off_board` of cut_lands speak for."""
    return sum(1 for f in facts["footprints"] for p in f["pads"] if _has_lands(p) and p.get("layers"))


def cut_lands(facts: dict) -> dict:
    """Pads whose copper the board edge, a cutout or a foreign non-plated hole reaches: `numbered` lands, `unnumbered`
    pads, `off_board` pads (nothing left on the board: not placed yet, or hanging off it), and
    `plated` pads with another item's plated hole in them (via in pad: normal, information only)."""
    out = {"numbered": [], "unnumbered": [], "off_board": [], "plated": []}
    for f in facts["footprints"]:
        for p in f["pads"]:
            for land in p.get("land") or ():
                if land["plated_lost_mm2"]:
                    out["plated"].append({"pad": pad_label(f, p), "layer": land["layer"],
                                          "mm2": land["plated_lost_mm2"]})
                if land["edge_lost_mm2"] + land["npth_lost_mm2"] <= 0:
                    continue
                kind = ("off_board" if land["retained_mm2"] <= AREA_EPS_MM2 else
                        "numbered" if _has_lands(p) else "unnumbered")
                out[kind].append(_land(facts, f, p, land))
    return out


def land_text(land: dict, before: float | None = None) -> str:
    """The contacts in the facts are tracks, vias and zone fills: an overlapping pad of the net is not among them."""
    where = []
    if land["edge_lost_mm2"]:
        where.append(f"board edge or cutout -{land['edge_lost_mm2']:.4g} mm2")
    if land["npth_lost_mm2"]:
        holes = ", ".join(f"{c['ref']} at ({c['pos'][0]:g}, {c['pos'][1]:g})" for c in land["cutters"])
        where.append(f"non-plated hole of {holes} -{land['npth_lost_mm2']:.4g} mm2")
    text = (f"pad {land['pad']} keeps {land['retained_pct']:g} % of its {land['layer']} copper"
            + ("" if before is None else f" (was {before:g} %)") + f": {'; '.join(where)}")
    if land["fragments"] > 1:
        text += (f"; in {land['fragments']} pieces, {land['fragments_without_copper']} without a track, via or "
                 "zone fill of its net")
    elif land["fragments_without_copper"] and land["net"]:
        text += "; no track, via or zone fill of its net on it"
    return text


def _lost_copper(facts: dict, fp: dict, pad: dict, land: dict):
    """The lost region of a land as seen from its pad's centre in the component's frame; None when not recorded."""
    if land.get("lost") is None:
        return None
    turn, flip = math.radians(fp["rot"]), _flipped(facts, fp)
    cos, sin = math.cos(turn), math.sin(turn)

    def local(p):
        x, y = p[0] - pad["pos"][0], p[1] - pad["pos"][1]
        x, y = x * cos - y * sin, y * cos + x * sin
        return [x, -y if flip else y]
    return _region([[[local(p) for p in ring] for ring in rings] for rings in land["lost"]])


def _other_cut(old: dict, new: dict, was, now, tolerance: float) -> str | None:
    """Why the cut of a land that lost no more copper than before is still another cut: a smaller pad, another cause
    or another place on the pad (`was`, `now`: _lost_copper). None when it is the same cut or a part of it."""
    if new["nominal_mm2"] < old["nominal_mm2"] * (1 - LAND_REL_TOL) - AREA_EPS_MM2:
        return f"the pad is smaller than before ({old['nominal_mm2']:.4g} -> {new['nominal_mm2']:.4g} mm2)"
    known = {c[k] for c in old["cutters"] for k in ("id", "ref")}
    if (any(new[k] > old[k] + max(AREA_EPS_MM2, LAND_REL_TOL * old[k]) for k in ("edge_lost_mm2", "npth_lost_mm2"))
            or any(c["id"] not in known and c["ref"] not in known for c in new["cutters"])):
        return "cut by something else than before"
    if was is None or now is None:
        return "whether at the same place is not recorded"
    # both outlines are polygons within `tolerance` of the true shape
    return "cut at another place than before" if now.difference(was.buffer(2 * tolerance)).area > AREA_EPS_MM2 else None


def land_changes(base: dict, cand: dict) -> dict:
    """Numbered lands of `cand` against `base`: {new, worse, unchanged, repaired}. Pads pair by the KIIDs of footprint
    and pad, by the pad's KIID where that is unique, else by reference, number and order; layers count from the
    component's side, so a flip compares like with like.

    `worse` lost more copper or fell into more pieces, or has another cut of the same or a smaller area (_other_cut:
    judged on the pad itself, so a part that moved along the edge, or together with what cuts it, is unchanged).

    A land without copper on the base board (a part not placed yet) is no reference: it counts as whole. A land that
    loses all its copper is a finding too, unless only the board edge took it and its part is new or was moved, or the
    base board had no outline to be on or off: that pad is off the board, and cut_lands and the edit summary list it
    there."""
    base = _named_alike(base, cand)
    placed = base.get("has_board_outline") is not False
    tolerance = max(facts.get("land_tolerance") or 0.0 for facts in (base, cand))
    def index(facts):
        full, ids, names = {}, defaultdict(list), defaultdict(list)
        for f in facts["footprints"]:
            for p in f["pads"]:
                full.setdefault((f["id"], p["id"]), (f, p))
                ids[p["id"]].append((f, p))
                names[f["ref"], p["number"]].append((f, p))
        return full, ids, names

    def pose(fp):
        return fp["pos"], fp["rot"], fp["layer"]

    def lands(facts, fp, pad):
        return {_across(facts, [x["layer"]], _flipped(facts, fp))[0]: (_land(facts, fp, pad, x), x)
                for x in pad.get("land") or () if x["edge_lost_mm2"] + x["npth_lost_mm2"] > 0}
    (bfull, bids, bnames), (cfull, cids, cnames) = index(base), index(cand)
    out = {"new": [], "worse": [], "unchanged": [], "repaired": []}

    def unique(pid):
        return len(bids.get(pid, ())) == 1 == len(cids.get(pid, ()))
    for (fid, pid), (f, p) in cfull.items():
        if not _has_lands(p):
            continue
        before = bfull.get((fid, pid))
        if before is None and unique(pid):
            before = bids[pid][0]
        if before is None:  # a replaced part: the pads of that name not paired yet, by KIID and then in order
            left, mine = ([x for x in names[f["ref"], p["number"]] if (x[0]["id"], x[1]["id"]) not in other
                           and not unique(x[1]["id"])] for names, other in ((bnames, cfull), (cnames, bfull)))
            for own in list(mine):
                twin = next((x for x in left if x[1]["id"] == own[1]["id"]), None)
                if twin and before is None and (own[0]["id"], own[1]["id"]) == (fid, pid):
                    before = twin
                if twin:
                    left.remove(twin)
                    mine.remove(own)
            if before is None:
                n = next(i for i, x in enumerate(mine) if (x[0]["id"], x[1]["id"]) == (fid, pid))
                before = left[n] if n < len(left) else None
        old, new = lands(base, *before) if before else {}, lands(cand, f, p)
        for side in sorted(set(old) | set(new)):
            (o, oraw), (n, nraw) = old.get(side, (None, None)), new.get(side, (None, None))
            was = o["retained_pct"] if o else 100.0
            bare = o is not None and o["retained_mm2"] <= AREA_EPS_MM2
            if bare:
                o = None
            if n is None:
                if o:
                    out["repaired"].append({**o, "text": f"pad {o['pad']} is whole again on {o['layer']} (was "
                                                         f"{was:g} %)"})
            elif n["retained_mm2"] <= AREA_EPS_MM2 and (bare or not n["npth_lost_mm2"] and (
                    before is None or not placed or pose(before[0]) != pose(f))):
                continue  # had no copper before, or its part was put off the board
            elif (n["lost_mm2"] > (o["lost_mm2"] if o else 0.0) + AREA_EPS_MM2
                    or o and n["fragments"] > o["fragments"]):
                out["worse" if o else "new"].append({**n, "text": land_text(n, was)})
            elif o and (why := _other_cut(o, n, _lost_copper(base, *before, oraw), _lost_copper(cand, f, p, nraw),
                                          tolerance)):
                out["worse"].append({**n, "text": f"{land_text(n, was)}; {why}"})
            else:
                out["unchanged"].append({**n, "text": land_text(n)})
    return out


def board_changes(base: dict, cand: dict) -> dict:
    """Outline, rule-area and land changes of `cand`, and `findings`: those that need the user's approval by name.
    `unnumbered_cut`: unnumbered pads that were not cut before, information only."""
    areas, lands = rule_area_changes(base, cand), land_changes(base, cand)
    known = {(x["id"], x["pad"]) for x in cut_lands(base)["unnumbered"]}
    return {"outline_changed": base.get("outline_sha1") != cand.get("outline_sha1"), "rule_areas": areas,
            "lands": lands, "unnumbered_cut": [land_text(x) for x in cut_lands(cand)["unnumbered"]
                                               if (x["id"], x["pad"]) not in known],
            "findings": [e["text"] for e in areas["relaxed"] + lands["new"] + lands["worse"]]}
