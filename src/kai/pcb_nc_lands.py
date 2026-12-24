"""Copper lands of an unused net on one footprint: which pads are one piece of copper, and the NC net of each land.

KiCad names the net of an unused pin `unconnected-(...)`; pins stacked under one no-connect flag share it. Separate
pads need names of their own (`..._1`, `..._2`), or KiCad asks for a track between them. Pads that touch are one land
and need one name. Contact is judged on the canonical pad copper (pcb_geometry_ops), whose polygons are inscribed:
polygons that meet are contact, polygons more than clear_gap() apart are a gap, and in between the extraction cannot
tell.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import chain, combinations, count

from shapely import unary_union

from .pcb_connectivity import _Find
from .pcb_query import drill_shape, polygons


def clear_gap(tolerance):
    """The distance in mm beyond which two extracted pads cannot touch. KiCad rounds the number of segments of an arc,
    8 or more per circle, so an outline stays up to 1.13 times the tolerance inside its pad (measured at 5 um: 5.32 um,
    and 5.61 um for custom pads with a stroked polygon). Custom pads with a Bezier curve can exceed it."""
    return round(2.4 * tolerance, 6)


def _copper(pad, layer, tolerance):
    """A pad's inscribed copper on a layer. Its barrel is copper even where the ring is not flashed: KiCad drops the
    number of a pad without plating, so none of those gets here."""
    copper = unary_union(polygons(pad["copper"].get(layer, [])))
    return copper if pad["drill"] is None else copper.union(drill_shape(pad["drill"], tolerance))


def lands(pads, tolerance, valid=bool):
    """(lands, assumed, undecided) of canonical `pads`, whatever their order.

    A land is a list of pads joined by proven contact on a shared copper layer, directly or through other pads. A pad
    has one net, so it joins its own layers. Pairs of lands the polygons cannot tell apart are {pads, layer, gap_mm}:
    `assumed` when both lands already carry one `valid` net each, which then decides (same net: one land), and
    `undecided` otherwise.
    """
    shapes = [{layer: _copper(pad, layer, tolerance) for layer in pad["layers"]} for pad in pads]
    find, near = _Find(), {}
    for i, j in combinations(range(len(pads)), 2):
        for layer in sorted(shapes[i].keys() & shapes[j].keys()):
            a, b = shapes[i][layer], shapes[j][layer]
            if a.intersects(b):
                find.join(i, j)
                break
            if (gap := a.distance(b)) <= clear_gap(tolerance):
                near.setdefault((i, j), (layer, gap))
    proven = [find.root(i) for i in range(len(pads))]
    nets = defaultdict(set)
    for root, pad in zip(proven, pads):
        nets[root].add(pad["net"])
    assumed, undecided = [], []
    for (i, j), (layer, gap) in near.items():
        a, b = nets[proven[i]], nets[proven[j]]
        if proven[i] == proven[j]:
            continue
        told = len(a) == len(b) == 1 and all(map(valid, a | b))
        (assumed if told else undecided).append(
            {"pads": sorted((pads[i]["id"], pads[j]["id"])), "layer": layer, "gap_mm": round(gap, 6)})
        if told and a == b:
            find.join(i, j)
    groups = defaultdict(list)
    for i, pad in enumerate(pads):
        groups[find.root(i)].append(pad)
    return (sorted(groups.values(), key=lambda land: min((p["pos"], repr(p["copper"])) for p in land)),
            assumed, undecided)


def nc_nets(base, pads, tolerance, *, taken=(), routed=None):
    """({lower-case pad id: NC net}, assumed, undecided, mixed) for one footprint's pads of the unused net `base`; no
    nets while a pair is undecided. `routed` maps the lower-case ids of pads on routed copper to the nets of its tracks
    and vias.

    A land keeps a name of its own (`base` or `base_N`): first one that its tracks or vias carry, then one on routed
    pads, then one that tells it from a land too close to judge, then the one that changes the fewest of its pads. The
    other lands get `base`, `base_1`, ... that are neither used here nor `taken`. Two exceptions spare routed copper:
    `mixed` lands keep every name that tracks or vias carry (KiCad accepts that on touching pads of one number and
    reports a short on those of different numbers), and lands of different pins may keep the same name, which is their
    net in the schematic.
    """
    def own(net):
        return net == base or net.startswith(base + "_")

    routed = routed or {}
    groups, assumed, undecided = lands(pads, tolerance, own)
    if undecided:
        return {}, assumed, undecided, []
    told = {pid for pair in assumed for pid in pair["pads"]}
    pins = [{p["number"] for p in land} for land in groups]
    fixed = [{p["net"] for p in land if p["id"].lower() in routed} for land in groups]
    carried = [{p["net"] for p in land if p["net"] in routed.get(p["id"].lower(), ())} for land in groups]
    claims = sorted(
        (net not in carried[n], net not in fixed[n], not any(p["id"] in told for p in land), len(land) - held,
         len(net), net, n)
        for n, land in enumerate(groups) for net, held in Counter(p["net"] for p in land).items() if own(net))
    names = [[] for _ in groups]  # the first one is the land's name
    for *_, net, n in claims:
        if (not names[n] or net in carried[n]) and all(
                net in fixed[n] and not pins[n] & pins[m] for m, kept in enumerate(names) if net in kept):
            names[n].append(net)
    for kept in names:
        if not kept:
            used = set(chain(*names))
            kept.append(next(net for net in chain([base], (f"{base}_{k}" for k in count(1)))
                             if net not in used and (net == base or net not in taken)))
    return ({p["id"].lower(): p["net"] if p["net"] in names[n] else names[n][0]
             for n, land in enumerate(groups) for p in land},
            assumed, undecided, [land for n, land in enumerate(groups) if len(names[n]) > 1])
