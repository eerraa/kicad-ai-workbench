"""Solder paste and holes on chosen exposed pads (part of kai pcb assembly; information only, no limit, no verdict).

  extract(run, board, hashes, timeout, at=AT) -> paste and mask openings and via filling of a private copy of the
      board (KiCad: pcb_paste_ops); `at` is the path its ContractError names. An opening whose outline is no valid
      polygon moves to `unsupported`. mask.unsupported is about mask.plot alone when KiCad plotted the regions
  shapes(openings, face), over(rows, copper) -> [(opening, polygons)] of a face, and those of them that overlap copper
  measure(board, land, paste, holes) -> result fields of one land; ContractError when something is not exact

Openings are what KiCad plots on the paste layer of the land's face, with the effective paste margin applied: the
pad's own, those of paste-only pads and paste graphics. Touching openings count as one. paste_share_pct is paste on
the land divided by the land's copper; via holes are not subtracted from either. hole_gap_mm is the smallest distance
from an opening of the land to any drilled hole that reaches the face, 0 when paste lies over the hole. Filled and
capped are the board file's via attributes (its board setting where a via follows that), not a fabrication result.
pad_holes counts the holes of pads in the land, such as a footprint's thermal vias; their filling is not known.
"""
from __future__ import annotations

import shapely
from shapely.geometry import MultiPoint, box

from . import core, pcb_io
from .kicad_backend import get_backend
from .pcb_contract import ContractError
from .pcb_query import SIDE_LAYER, polygons

EPS = 1e-6
AT = "/assembly/exposed_pads"


def hole_row(hole):
    return {k: v for k, v in hole.items() if k not in ("shape", "layers")}


def extract(run, board, hashes, timeout, at=AT):
    if timeout <= 0:
        raise ContractError(at, "no time left for the KiCad extraction")
    temp = pcb_io.allocate_temp(run, "pcb-paste")
    try:
        copy, out = temp / board.name, temp / "paste.json"
        for role, suffix in (("board", ".kicad_pcb"), ("project", ".kicad_pro"), ("rules", ".kicad_dru")):
            if hashes[role] is not None:
                core.copy_file(board.with_suffix(suffix), copy.with_suffix(suffix))
        pcb_io.check_input_hashes(run, copy, hashes)
        res = get_backend().extract_paste(copy, out, cwd=temp, timeout=timeout,
                                          env=dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(temp)))
        if res.returncode or not out.is_file():
            raise ContractError(at, f"KiCad extraction exited {res.returncode}: {res.stderr.strip()[-300:]}")
        found = core.read_json(out)
    finally:
        core.remove_tree(temp, run.path)
    for source in (found, found.get("mask", {})):
        if "openings" in source:
            source["openings"] = [o for o in source["openings"] if _valid(o, source["unsupported"])]
        if source.get("plot") is not None:
            source["unsupported"] = []  # an item that cannot be reproduced only leaves its region without a name
            source["plot"] = [o for o in source["plot"] if _valid(o, source["unsupported"])]
    return found


def _valid(opening, unsupported):
    try:
        polygons(opening["polygons"])
    except ContractError as exc:
        corners = MultiPoint([p for ring in opening["polygons"] for p in ring["outer"]])
        unsupported.append({"id": opening["id"], "side": opening["side"], "reason": exc.reason,
                            "box": list(corners.bounds)})
        return False
    return True


def shapes(openings, face):
    return [(o, shapely.union_all(polygons(o["polygons"]))) for o in openings if o["side"] == face]


def over(rows, copper):
    return [(o, shape) for o, shape in rows if shape.intersection(copper).area > EPS]


def measure(board, land, paste, holes):
    pads = [board.pad(uid) for uid in land]
    faces = [f for f, layer in SIDE_LAYER.items() if any(layer in p["layers"] for p in pads)]
    copper = {f: shapely.union_all([s for uid in land for s in polygons(
        board.sides["pads"][uid][1].get(SIDE_LAYER[f], []))]) for f in faces}
    faces = [f for f in faces if copper[f].area > EPS]
    if len(faces) != 1:
        raise ContractError(AT, f"expected a land on one outer copper layer, found {len(faces)}"
                            + ("; select the pad by uuid" if faces else ""))
    face, = faces
    copper = copper[face]
    if blocked := [u for u in paste["unsupported"] if u["side"] == face and box(*u["box"]).intersects(copper)]:
        raise ContractError(AT, "; ".join(f"{u['id']}: {u['reason']}" for u in blocked))
    openings = over(shapes(paste["openings"], face), copper)
    printed = shapely.union_all([s for _, s in openings])
    on_face = [h for h in holes if SIDE_LAYER[face] in h["layers"]]
    inside = [h for h in on_face if h["shape"].intersects(copper)]
    vias = [{**hole_row(h), **paste["vias"].get(h["id"].lower(), {"filled": None, "capped": None})}
            for h in inside if h["kind"] == "via"]
    if unknown := [v["id"] for v in vias if v["filled"] is None or v["capped"] is None]:
        raise ContractError(AT, "unknown filling or capping of via " + ", ".join(unknown))
    gap, nearest = min(((h["shape"].distance(printed), h) for h in on_face), key=lambda r: (r[0], r[1]["id"]),
                       default=(None, None)) if openings else (None, None)
    on_pad = printed.intersection(copper).area
    return {"state": "measured", "pads": pads, "face": face, "pad_mm2": copper.area,
            "openings": len(shapely.get_parts(printed)), "paste_mm2": printed.area, "paste_on_pad_mm2": on_pad,
            "paste_share_pct": 100 * on_pad / copper.area,
            "paste_items": [{"id": o["id"], "kind": o["kind"], "margin_mm": o["margin_mm"], "area_mm2": s.area}
                            for o, s in openings],
            "hole_gap_mm": gap, "nearest_hole": nearest and hole_row(nearest),
            "paste_over_holes_mm2": printed.intersection(shapely.union_all([h["shape"] for h in on_face])).area,
            "vias": vias, "via_count": len(vias), "vias_filled": sum(v["filled"] for v in vias),
            "vias_capped": sum(v["capped"] for v in vias), "pad_holes": len(inside) - len(vias)}


def line(row):
    head = f"exposed pad {row['name']}: {row['state']}"
    if row["state"] != "measured":
        return head
    near = row["nearest_hole"]
    gap = "no hole to paste distance" if near is None else (
        f"smallest hole to paste {row['hole_gap_mm']:.4f} mm ({near['kind']} {near['id']})")
    drilled = f", {row['pad_holes']} pad holes (filling unknown)" if row["pad_holes"] else ""
    return (f"{head} on {row['face']}, {row['openings']} paste openings, {row['paste_share_pct']:.2f} % of "
            f"{row['pad_mm2']:.4f} mm2, {gap}, {row['via_count']} vias ({row['vias_filled']} filled, "
            f"{row['vias_capped']} capped){drilled}, no limit applied")
