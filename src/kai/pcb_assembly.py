"""Mounted plugs, probes and height limits against placed parts, board edge and holes; 3D models (diagnostic).

Public API (CLI: kai pcb assembly):
  assembly(run, geometry, section, *, selector="work", fills, all_models=False, out_dir=None, budgets=Budgets())
      -> P1 result envelope, schema_version kai.pcb-assembly-result/1
  validate_section(section, path) -> the profile's `assembly` section, structure checked

The section holds these lists. A list the profile leaves out is a missing input; [] states that there is none:
  heights        {"ref"} or {"footprint": "Lib:Name"} (ref wins), "height_mm" above the part's own board surface,
                 "back_height_mm" (optional: leads, pins and posts beyond the other surface), "basis"
  plugs, probes  {"name", "ref": the footprint it mates with, "side": "same" | "opposite" board surface of that
                 footprint, "polygon", "z_mm": [low, high], "clearance_mm", "basis"}; a probe may name its intended
                 "contacts": [pad numbers]
  height_limits  {"name", "side": "F" | "B", "polygon": board coordinates or null for the whole side, "max_mm", "basis"}
  power_loops    {"name", "pads": at least four pad selectors of pcb_path, in loop order}
  exposed_pads   pad selectors of pcb_path whose paste and holes are measured. Optional: without it nothing is measured
  terminals      {"name", "ref" or "footprint" (ref wins), "pad": number, "side", "polygon": the terminal's solder face,
                 "basis"}, read by kai pcb lands only. Optional
An envelope polygon is in the footprint's own frame, as the footprint editor shows it (mm, y down), and must
contain the mated body with its insertion travel. z counts from the board surface of `side` outwards; a negative z
reaches into or beyond the board. `basis` names where a dimension comes from.

Every fitted footprint (not marked DNP) is an obstacle: on its own surface its courtyard, pads and holes up to
height_mm, on the other surface its drilled pads, holes and courtyard there up to back_height_mm. Both are straight
prisms, so distance_mm holds to the recorded extraction tolerance. A courtyard is not the component body. Height 0 is no
obstacle; a part without a courtyard on its surface, or with a back_height_mm but nothing to place it on the other
surface, has an unknown extent and needs input. States of an envelope:
  conflict     closer than clearance_mm to an obstacle, or, for an envelope reaching below its surface, to the board
               material (outline less cutouts and pad holes; edge "not_reached": it stays above or below the board);
               a probe without any copper pad of its footprint, or without a named contact, under it on its surface
  needs_input  the footprint, a height that decides the result or the extent of any part is missing. Never clear.
  clear        neither; not_fitted: the plug's own footprint is marked DNP.
A height limit is judged the same way, without clearance; a polygon that meets neither board nor part needs input.
foreign_copper of a probe is the smallest plan-view distance from the pads it contacts to a track, via, pad, fill or
copper graphic of another net on that surface. The contacted pads themselves are left out: their spacing belongs to
the footprint. It has no limit and does not consider solder mask. missing_contacts is null when none are named.

overlapping_holes: every pair of drilled holes, vias included, that share plan-view area and a drilled layer span.
exposed_pads: pcb_paste. Both are information without a verdict.

models: every fitted footprint's 3D model references, resolved by library.FootprintResolver as the project sees
them (the edit copy's or the run's tree, else the source folder): ok, no_model, hidden, unresolved, unreadable or
unchecked. Files are only opened to see that they can be read; an online-only cloud file is unchecked, never downloaded.
The state is the worst of the visible models; hidden: the footprint has only hidden ones, which are not looked for. The
list holds every state but ok; models_scope says so and counts the fitted footprints by state. all_models adds
model_inventory, the rows of all fitted footprints with their model references.

power_loops: the leg between consecutive pads (the last joins the first) is routed copper on one net
(pcb_path.Board.leg) or the inside of a component. Totals and the enclosed plan-view area exist only when every
copper leg is routed: zone copper has no length. A loop through a footprint marked DNP is not_fitted.

The result is complete only when nothing needs input and no model is unchecked; otherwise it is incomplete and
`partial` carries the findings. out_dir receives highlight.json: the envelopes in board coordinates and the
conflicting footprints, for pcb_render's highlight. Nothing here is a gate.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import math
import os
from pathlib import Path
import stat
import time

import shapely
from shapely.geometry import MultiPolygon, Polygon
from shapely.strtree import STRtree

from . import library, pcb_io, pcb_paste, project
from .board_findings import to_board
from .pcb_contract import ContractError, _list, _number, _object, _point, _text
from .pcb_coverage import NOT_ASSESSED as ELECTRICAL_NOT_ASSESSED
from .pcb_path import Board, check_selectors
from .pcb_query import (COPPER_KINDS, FILL_STATES, SIDE_LAYER, Budgets, check_budgets, drill_shape, execute,
                        item_copper, load, polygons, resolve)
from .pcb_render import write_highlight


VERSION = "kai.pcb-assembly-result/1"
LISTS = ("heights", "plugs", "probes", "height_limits", "power_loops")
OPTIONAL_LISTS = ("exposed_pads", "terminals")
NOT_ASSESSED = (
    "component bodies: courtyard outlines and declared heights are used, 3D model shapes are not opened",
    "connectors and test pads without a declared plug or probe: not assessed",
    "plugs and probes against each other, cables, enclosure and other boards: not assessed",
    "mating force, insertion movement outside the declared polygon and mechanical tolerance: not assessed",
    "plugs over tracks, vias, pads and zone copper, such as a metal shell on solder mask: not assessed",
    "solder mask: not considered; a probe's foreign_copper counts covered and bare copper alike",
    "paste and via filling of pads the profile does not list in exposed_pads, mask apertures, stencil and solder "
    "quality: not assessed",
    "design variants: only the board's own DNP state is used",
    "current, heating and inductance of power loops: not assessed",
    *ELECTRICAL_NOT_ASSESSED)
EPS = 1e-6  # mm: the stored coordinate grid
HOLE_TOLERANCE = 1e-5  # mm: chord deviation of a drill disk; drills are stored exactly
RECALL_ON_DATA_ACCESS = 0x400000  # Windows file attribute missing from `stat`: reading would download the file


# --- the profile section ---

def _polygon(value, path):
    if len(_list(value, path)) < 3:
        raise ContractError(path, "expected at least three points")
    for i, point in enumerate(value):
        _point(point, f"{path}/{i}")
    shape = Polygon(value)
    if not shape.is_valid or not shape.area:
        raise ContractError(path, "expected a simple polygon with an area")


def _choice(value, path, allowed):
    if value not in allowed:
        raise ContractError(path, "expected " + " or ".join(map(repr, allowed)))


def validate_section(section, path="/assembly"):
    """Structure of a profile's `assembly` section (module docstring); absent lists are allowed here."""
    _object(section, path, (), (*LISTS, *OPTIONAL_LISTS))
    for key, entries in section.items():
        seen = set()
        for i, entry in enumerate(_list(entries, f"{path}/{key}")):
            at = f"{path}/{key}/{i}"
            if key == "exposed_pads":
                check_selectors([entry], at)
                name = tuple(sorted(entry.items()))
            elif key in ("heights", "terminals"):
                by = "ref" if isinstance(entry, dict) and "ref" in entry else "footprint"
                _object(entry, at, *(((by, "height_mm", "basis"), ("back_height_mm",)) if key == "heights" else
                                     ((by, "name", "pad", "side", "polygon", "basis"),)))
                for field in (by,) if key == "heights" else (by, "name", "pad"):
                    _text(entry[field], f"{at}/{field}")
                name = by, entry[by], entry.get("name")
                for field in ("height_mm", "back_height_mm"):
                    _number(entry.get(field, 0), f"{at}/{field}", minimum=0)
            else:
                _object(entry, at, {"height_limits": ("name", "side", "polygon", "max_mm", "basis"),
                                    "power_loops": ("name", "pads")}.get(
                                        key, ("name", "ref", "side", "polygon", "z_mm", "clearance_mm", "basis")),
                        ("contacts",) if key == "probes" else ())
                name = entry["name"]
                _text(name, at + "/name")
            if name in seen:
                raise ContractError(at, "listed twice")
            seen.add(name)
            if key == "exposed_pads":
                continue
            if key == "power_loops":
                check_selectors(entry["pads"], at + "/pads")
                if len(entry["pads"]) < 4:
                    raise ContractError(at + "/pads", "a loop passes two components: expected at least four pads")
                continue
            _text(entry["basis"], at + "/basis")
            if key == "height_limits":
                _choice(entry["side"], at + "/side", ("F", "B"))
                _number(entry["max_mm"], at + "/max_mm", minimum=0)
                if entry["polygon"] is not None:
                    _polygon(entry["polygon"], at + "/polygon")
            elif key != "heights":
                _choice(entry["side"], at + "/side", ("same", "opposite"))
                _polygon(entry["polygon"], at + "/polygon")
                if key == "terminals":
                    continue
                _text(entry["ref"], at + "/ref")
                _point(entry["z_mm"], at + "/z_mm")
                if entry["z_mm"][0] >= entry["z_mm"][1]:
                    raise ContractError(at + "/z_mm", "expected [low, high] with low < high")
                _number(entry["clearance_mm"], at + "/clearance_mm", positive=True)
                if "contacts" in entry:
                    for number in _list(entry["contacts"], at + "/contacts"):
                        _text(number, at + "/contacts")
                    if not entry["contacts"] or len(set(entry["contacts"])) != len(entry["contacts"]):
                        raise ContractError(at + "/contacts", "expected unique pad numbers")
    return section


# --- the board file: what the canonical geometry does not carry ---

def _board_file(path):
    """({footprint UUID: {"fpid", "dnp", "models", "embedded"}}, board thickness in mm)."""
    root, _ = library.parse_sexpr(path.read_text(encoding="utf-8"))

    def value(form, head):
        return next((c[1] for c in library._children(form, head) if len(c) > 1), None)
    thickness = value(next(iter(library._children(root, "general")), []), "thickness")
    if thickness is None:
        raise ContractError("/board", "the board file has no thickness")
    embedded = library.embedded_names(root)
    forms = {value(f, "uuid").lower(): {
        "fpid": f[1], "dnp": any("dnp" in attr for attr in library._children(f, "attr")),
        "models": library.footprint_models(f), "embedded": embedded | library.embedded_names(f)}
        for f in library._children(root, "footprint")}
    return forms, float(thickness)


def _resolvers(run, selector, path):
    """The model resolvers of a project run, in order: the board's project (an edit copy is a full tree; other scratch
    boards belong to work), then the source folder for files kai did not copy."""
    if not selector.startswith(("edit:", "original")):
        path = run.project_files("work")["pcb"]
    pro = path.with_suffix(".kicad_pro")
    out = [library.FootprintResolver(path.parent, pro)]
    if not project.source_root_problem(run.meta):
        source = Path(run.meta["source_root"]) / run.meta["project_rel_dir"]
        out.append(library.FootprintResolver(source, pro, load_project_table=False))
    return out


def _model(raw, embedded, resolvers):
    """{"model", "status", "reason"} of one visible model reference."""
    found = [r.model(raw, embedded) for r in resolvers]
    best = min(found, key=lambda f: ("resolved", "unchecked", "unresolved").index(f["status"]))
    status, reason = best["status"], best.get("reason")
    if "path" in best:
        try:
            attributes = getattr(os.stat(best["path"]), "st_file_attributes", 0)
            if attributes & (stat.FILE_ATTRIBUTE_OFFLINE | RECALL_ON_DATA_ACCESS):
                return {"model": raw, "status": "unchecked", "reason": f"{best['path']} is an online-only cloud file: "
                                                                       "not downloaded"}
            with open(best["path"], "rb") as stream:
                if not stream.read(1):
                    status, reason = "unreadable", f"{best['path']} is empty"
        except OSError as exc:
            status, reason = "unreadable", f"{best['path']}: {exc.strerror or exc}"
    return {"model": raw, "status": status, "reason": reason}


def _models(fitted, forms, resolvers, clock):
    """One row per fitted footprint; its state is the worst of its visible models."""
    rows, known = [], {}
    for fp in fitted:
        clock.check()
        form = forms[fp["id"].lower()]
        files = []
        for raw, visible in form["models"]:
            if visible:
                key = raw, frozenset(form["embedded"])
                if key not in known:
                    known[key] = _model(raw, form["embedded"], resolvers)
                files.append(known[key])
        states = {f["status"] for f in files}
        state = next((s for s in ("unresolved", "unreadable", "unchecked") if s in states),
                     "ok" if files else "hidden" if form["models"] else "no_model")
        rows.append({"ref": fp["ref"], "id": fp["id"], "footprint": form["fpid"], "state": state,
                     "files": [f for f in files if f["status"] != "resolved"]})
    return rows


# --- envelopes against obstacles ---

def _drills(pads, tolerance):
    return [drill_shape(p["drill"], tolerance) for p, _ in pads if p["drill"]]


def _obstacles(fitted, forms, pads_of, heights, tolerance):
    """What stands on each board surface: {"face", "field", "region", "height" (None: not declared), "bounded"}."""
    by_ref, by_name = ({h[k]: h for h in heights if k in h} for k in ("ref", "footprint"))
    out = []
    for fp in fitted:
        fpid, pads = forms[fp["id"].lower()]["fpid"], pads_of[fp["id"].lower()]
        height = by_ref.get(fp["ref"]) or by_name.get(fpid) or {}
        for face, layer in SIDE_LAYER.items():
            own = face == fp["side"]
            court = polygons(fp["courtyards"].get(face + ".CrtYd", []))
            standing = pads if own else [(p, copper) for p, copper in pads if p["drill"]]
            field = "height_mm" if own else "back_height_mm"
            if not own and not court and not standing and not height.get(field):
                continue
            region = shapely.union_all([*court, *_drills(standing, tolerance),
                                        *(s for _, copper in standing for s in polygons(copper.get(layer, [])))])
            if height.get(field) != 0:
                out.append({"ref": fp["ref"], "id": fp["id"], "footprint": fpid, "face": face, "field": field,
                            "region": region, "height": height.get(field),
                            "bounded": bool(court or standing and not own)})
    return out


def _gap(a, b):
    return max(a[0] - b[1], b[0] - a[1], 0.0)


def _row(obstacle, state, **values):
    return {**{k: obstacle[k] for k in ("ref", "id", "footprint", "face", "field")},
            "height_mm": obstacle["height"], "state": state, **values}


def _judge(shape, face, z, clearance, obstacles, thickness):
    """(rows of the obstacles within plan-view clearance, the nearest clear one) of an envelope."""
    rows, nearest = [], None
    for o in obstacles:
        if o["region"].is_empty:  # no extent at all: reported once as not bounded
            continue
        plan = shape.distance(o["region"])
        height = math.inf if o["height"] is None else o["height"]
        distance = math.hypot(plan, _gap(z, (0.0, height) if o["face"] == face else (-thickness - height, -thickness)))
        near = distance < clearance - EPS
        state = "clear" if not near else "needs_input" if o["height"] is None else "conflict"
        if state == "clear" and (nearest is None or distance < nearest["distance_mm"]):
            nearest = {"ref": o["ref"], "distance_mm": distance}
        if near or plan < clearance - EPS:
            rows.append(_row(o, state, plan_distance_mm=plan, overlap_mm2=shape.intersection(o["region"]).area,
                             distance_mm=None if state == "needs_input" else distance))
    return rows, nearest


def _edge(shape, z, clearance, material, thickness):
    """An envelope that reaches below its surface against the board material around it."""
    if z[0] >= 0 or z[1] <= -thickness:
        return {"state": "not_reached", "distance_mm": None, "overlap_mm2": None}
    distance = shape.distance(material)
    return {"state": "conflict" if distance < clearance - EPS else "clear", "distance_mm": distance,
            "overlap_mm2": shape.intersection(material).area}


def _foreign(contacts, copper):
    """The copper of another net nearest to the contacted pads in plan view, these pads left out; a pad without a net
    is foreign to all."""
    best, own = None, {pad["id"] for pad, _ in contacts}
    for pad, shape in contacts:
        for kind, item, ref, other in copper:
            if item["id"] in own or (pad["net"] and item["net"] == pad["net"]):
                continue
            distance = shape.distance(other)
            if best is None or distance < best["distance_mm"]:
                best = {"distance_mm": distance, "contact": pad["number"], "contact_net": pad["net"], "kind": kind,
                        "id": item["id"], "net": item["net"], "ref": ref}
    return best


# --- drilled holes ---

def _holes(geometry, sides, refs):
    """Every drilled hole with its exact-size shape; a pad's hole passes the whole board."""
    out = []
    for pad, _ in sides["pads"].values():
        if pad["drill"]:
            out.append({"kind": "pad", "id": pad["id"], "ref": refs[pad["footprint"].lower()], "number": pad["number"],
                        "net": pad["net"], "plated": pad["plated"], "pos": pad["drill"]["pos"],
                        "size_mm": pad["drill"]["size"], "layers": geometry["layers"],
                        "shape": drill_shape(pad["drill"], HOLE_TOLERANCE)})
    for via, _ in sides["vias"].values():
        size = [via["drill"], via["drill"]]
        out.append({"kind": "via", "id": via["id"], "ref": None, "number": None, "net": via["net"], "plated": True,
                    "pos": via["pos"], "size_mm": size, "layers": via["layers"],
                    "shape": drill_shape({"pos": via["pos"], "size": size, "rotation": 0}, HOLE_TOLERANCE)})
    return sorted(out, key=lambda h: h["id"])


def _overlapping_holes(holes, clock):
    """Pairs of holes that share plan-view area and at least one drilled layer span (stacked microvias do not)."""
    shapes, out = [h["shape"] for h in holes], []
    pairs = STRtree(shapes).query(shapes, predicate="intersects").T.tolist() if shapes else []
    clock.charge_pairs(len(pairs))
    for i, k in pairs:
        if i < k and len(set(holes[i]["layers"]) & set(holes[k]["layers"])) > 1:
            common = shapes[i].intersection(shapes[k])
            if common.area > EPS:
                out.append({"holes": [pcb_paste.hole_row(holes[n]) for n in (i, k)], "area_mm2": common.area,
                            "pos": [common.centroid.x, common.centroid.y]})
    return out


# --- power loops ---

def _loop(board, entry, path):
    """Legs, totals and enclosed plan-view area of one declared loop."""
    lands = [board.select(s, f"{path}/pads/{i}") for i, s in enumerate(entry["pads"])]
    legs, ring = [], []
    for a, b in zip(lands, lands[1:] + lands[:1]):
        pads = board.pad(a[0]), board.pad(b[0])
        leg = {"from": pads[0], "to": pads[1]}
        if pads[0]["net"] == pads[1]["net"] and set(a) != set(b):
            found = min((board.leg(p, q) for p in a for q in b),
                        key=lambda r: (r["status"] != "routed", r["total_mm"] or 0))
            leg.update(kind="copper", status=found["status"], alternatives=found["alternatives"], **{
                k: found.get(k) for k in ("length_mm", "travel_mm", "total_mm", "transitions", "vias")})
            ring += found.get("polyline", [])
        elif board.item(a[0])["footprint"].lower() == board.item(b[0])["footprint"].lower() and set(a) != set(b):
            leg.update(kind="component", straight_mm=math.dist(pads[0]["pos"], pads[1]["pos"]))
            ring += [pads[0]["pos"], pads[1]["pos"]]
        else:
            names = " and ".join(f"{p['ref']}.{p['number']}" for p in pads)
            raise ContractError(path + "/pads", names + " are one land or share neither a net nor a component")
        legs.append(leg)
    states = {leg["status"] for leg in legs if leg["kind"] == "copper"}
    state = "unreached" if "unreached" in states else "zone_copper" if "area" in states else "measured"
    out = {"name": entry["name"], "state": state, "legs": legs,
           **dict.fromkeys(("length_mm", "total_mm", "transitions", "vias", "area_mm2"))}
    if state == "measured":
        for key in ("length_mm", "total_mm", "transitions", "vias"):
            out[key] = sum(leg[key] for leg in legs if leg["kind"] == "copper")
        points = [p for p, q in zip(ring, ring[1:] + ring[:1]) if list(p) != list(q)]
        line = shapely.LineString([*points, points[0]]) if len(points) > 2 else None
        out["area_mm2"] = 0.0 if line is None else sum(
            p.area for p in shapely.polygonize([shapely.unary_union(line)]).geoms)
    return out


# --- the command ---

def assembly(run, geometry, section, *, selector="work", fills, all_models=False, out_dir=None,
             budgets=Budgets()) -> dict:
    """Check the declared envelopes, limits and loops and the 3D models of one board (module docstring)."""
    if fills not in FILL_STATES:
        raise ContractError("/parameters/fills", "expected 'saved' or 'refilled'")
    section = {} if section is None else validate_section(section)
    parameters = {"board": selector, "fills": fills, "assembly": section, "all_models": all_models,
                  "budgets": check_budgets(budgets)}
    needs = []

    def need(what, reason):
        needs.append({"input": what, "reason": reason})

    def compute(clock, hashes, warnings):
        all_copper = any(section.get(key) for key in ("probes", "power_loops", "exposed_pads"))
        kinds = ("footprints", "outline", *(COPPER_KINDS if all_copper else ("pads", "vias")))
        g = load(geometry, "geometry", kinds, hashes, budgets)
        path = pcb_io.resolve_board(run, selector, expected_hashes=g["provenance"]["input_hashes"])
        forms, thickness = _board_file(path)
        if set(forms) != {fp["id"].lower() for fp in g["footprints"]}:
            raise ContractError("/geometry/footprints", "the geometry and the board file list different footprints")
        for key in LISTS:
            if key not in section:
                need(key, f"the run's profile declares no assembly.{key} ([] states that there is none)")
        tolerance = g["provenance"]["tolerance"]
        pads_of = defaultdict(list)
        sides, refs = resolve(g, fills, "geometry"), {fp["id"].lower(): fp["ref"] for fp in g["footprints"]}
        for pad, copper in sides["pads"].values():
            pads_of[pad["footprint"].lower()].append((pad, copper))
        outline = MultiPolygon(polygons(g["outline"]))
        by_ref = defaultdict(list)
        for fp in g["footprints"]:
            by_ref[fp["ref"]].append(fp)
        fitted = sorted((fp for fp in g["footprints"] if not forms[fp["id"].lower()]["dnp"]),
                        key=lambda fp: (fp["ref"], fp["id"]))
        obstacles = _obstacles(fitted, forms, pads_of, section.get("heights", []), tolerance)
        material = outline.difference(
            shapely.union_all(_drills([p for pads in pads_of.values() for p in pads], tolerance)))
        unknown = sorted({h["ref"] for h in section.get("heights", ()) if "ref" in h} - set(by_ref))
        if unknown:
            warnings.append("assembly.heights names references that are not on this board: " + ", ".join(unknown))
        missing = {}  # (footprint name, field) -> refs whose height decides a result

        def rows_state(rows):
            for row in rows:
                if row["state"] == "needs_input":
                    missing.setdefault((row["footprint"], row["field"]), set()).add(row["ref"])
            return {row["state"] for row in rows}

        on_face = {}  # face -> [(kind, item, footprint reference, polygon)] of its outer copper layer

        def face_copper(face):
            if face not in on_face:
                on_face[face] = [(kind, item, refs.get((item.get("footprint") or "").lower()), shape)
                                 for kind in COPPER_KINDS for item, selected in sides[kind].values()
                                 if SIDE_LAYER[face] in (item["layers"] if "layers" in item else [item["layer"]])
                                 for shape in item_copper(kind, item, selected, tolerance, budgets)
                                 .get(SIDE_LAYER[face], [])]
            return on_face[face]
        envelopes, limits, lines, marked = [], [], [], set()
        for kind in ("plugs", "probes"):
            for entry in section.get(kind, ()):
                clock.charge_pairs(len(obstacles) + 1)
                row = {"kind": kind[:-1], **{k: entry[k] for k in ("name", "ref", "clearance_mm", "z_mm", "basis")},
                       "state": "needs_input", "face": None, "polygon": None, "obstacles": [], "nearest": None,
                       "edge": None, "outside_board_mm2": None, "contacts": None}
                if kind == "probes":
                    row.update(missing_contacts=None, foreign_copper=None)
                envelopes.append(row)
                owners = by_ref[entry["ref"]]
                if len(owners) != 1:
                    need(f"{kind}/{entry['name']}", f"{entry['ref']} names {len(owners)} footprints of this board")
                    continue
                owner = owners[0]
                if kind == "plugs" and forms[owner["id"].lower()]["dnp"]:
                    row["state"] = "not_fitted"
                    continue
                face = owner["side"] if entry["side"] == "same" else "B" if owner["side"] == "F" else "F"
                points = [to_board(p, owner["pos"], owner["rotation"], owner["side"] == "B") for p in entry["polygon"]]
                shape = Polygon(points)
                found, nearest = _judge(shape, face, entry["z_mm"], entry["clearance_mm"],
                                        [o for o in obstacles if o["id"] != owner["id"]], thickness)
                edge = _edge(shape, entry["z_mm"], entry["clearance_mm"], material, thickness)
                states = rows_state(found) | {edge["state"]}
                row.update(face=face, polygon=points, obstacles=found, nearest=nearest, edge=edge,
                           outside_board_mm2=shape.difference(outline).area)
                if kind == "probes":
                    lands = [(pad, polygons(copper.get(SIDE_LAYER[face], [])))
                             for pad, copper in pads_of[owner["id"].lower()]]
                    touched = [(pad, shapely.union_all(land)) for pad, land in lands
                               if any(s.intersects(shape) for s in land)]
                    row["contacts"] = sorted({pad["number"] for pad, _ in touched})
                    if "contacts" in entry:
                        row["missing_contacts"] = sorted(set(entry["contacts"]) - set(row["contacts"]))
                    clock.charge_pairs(len(touched) * len(face_copper(face)))
                    row["foreign_copper"] = _foreign(touched, face_copper(face))
                    states |= {"conflict"} if row["missing_contacts"] or not touched else set()
                row["state"] = next((s for s in ("conflict", "needs_input") if s in states), "clear")
                lines.append([*points, points[0]])
                marked |= {o["id"] for o in found if o["state"] == "conflict"}
        for entry in section.get("height_limits", ()):
            clock.charge_pairs(len(obstacles) + 1)
            shape = None if entry["polygon"] is None else Polygon(entry["polygon"])
            found = []
            for o in obstacles:
                overlap = (o["region"] if shape is None else shape.intersection(o["region"])).area
                if o["face"] == entry["side"] and overlap > EPS and (
                        o["height"] is None or o["height"] > entry["max_mm"] + EPS):
                    found.append(_row(o, "needs_input" if o["height"] is None else "conflict", overlap_mm2=overlap))
            states = rows_state(found)
            if shape is not None and not any(shape.intersects(r) for r in (outline, *(o["region"] for o in obstacles))):
                states = {"needs_input"}
                need(f"height_limits/{entry['name']}", "the polygon lies off the board: expected board coordinates")
            limits.append({**entry, "state": next((s for s in ("conflict", "needs_input") if s in states), "clear"),
                           "obstacles": found})
            if shape is not None:
                lines.append([*entry["polygon"], entry["polygon"][0]])
            marked |= {o["id"] for o in found if o["state"] == "conflict"}
        if envelopes or limits:
            open_parts = sorted({o["ref"] for o in obstacles if not o["bounded"]})
            if open_parts:
                for row in (*envelopes, *limits):
                    row["state"] = "needs_input" if row["state"] == "clear" else row["state"]
                need("courtyards", "no courtyard on the side where they stand, so their extent is unknown (declare "
                                   "height_mm or back_height_mm 0 where nothing stands): " + ", ".join(open_parts))
        needs.extend({"input": "heights", "footprint": fpid, "field": field, "refs": sorted(refs),
                      "reason": f"{field} of {fpid} decides a result: {', '.join(sorted(refs))}"}
                     for (fpid, field), refs in sorted(missing.items()))
        loops, board = [], Board(g, fills, clock, budgets) if all_copper else None
        for i, entry in enumerate(section.get("power_loops", ())):
            clock.check()
            try:
                loop = _loop(board, entry, f"/assembly/power_loops/{i}")
                if any(forms[board.item(leg["from"]["id"])["footprint"].lower()]["dnp"] for leg in loop["legs"]):
                    loop = {"name": entry["name"], "state": "not_fitted", "legs": []}
                loops.append(loop)
            except ContractError as exc:
                loops.append({"name": entry["name"], "state": "needs_input", "legs": []})
                need(f"power_loops/{entry['name']}", exc.reason)
        holes = _holes(g, sides, refs)
        exposed, paste = [], None
        for i, entry in enumerate(section.get("exposed_pads", ())):
            name = entry.get("uuid") or f"{entry['ref']}.{entry['pad']}"
            row = {"name": name, "state": "needs_input"}
            exposed.append(row)
            try:
                land = board.select(entry, f"/assembly/exposed_pads/{i}")
                if forms[board.item(land[0])["footprint"].lower()]["dnp"]:
                    row["state"] = "not_fitted"
                    continue
                if paste is None:
                    paste = pcb_paste.extract(run, path, g["provenance"]["input_hashes"],
                                              clock.deadline - time.perf_counter())
                row.update(pcb_paste.measure(board, land, paste, holes))
            except ContractError as exc:
                need(f"exposed_pads/{name}", exc.reason)
        models = _models(fitted, forms, _resolvers(run, selector, path), clock)
        if unchecked := [m["ref"] for m in models if any(f["status"] == "unchecked" for f in m["files"])]:
            need("3D models", "references kai cannot check: " + ", ".join(unchecked))
        scope = {"listed": "exceptions", "fitted": len(models),
                 "states": dict(Counter(m["state"] for m in models).most_common())}
        data = {"tolerance": tolerance, "fills": fills, "board_thickness_mm": thickness, "envelopes": envelopes,
                "height_limits": limits, "power_loops": loops, "exposed_pads": exposed,
                "overlapping_holes": _overlapping_holes(holes, clock),
                "models": [m for m in models if m["state"] != "ok"], "models_scope": scope,
                "not_fitted": sorted(fp["ref"] for fp in g["footprints"] if forms[fp["id"].lower()]["dnp"]),
                "needs_input": needs, "not_assessed": list(NOT_ASSESSED)}
        if all_models:
            data["model_inventory"] = [{**m, "references": [
                {"model": raw, "visible": visible} for raw, visible in forms[m["id"].lower()]["models"]]}
                for m in models]
        data["summary"] = {**{key: dict(Counter(r["state"] for r in rows)) for key, rows in (
            ("envelopes", envelopes), ("height_limits", limits), ("power_loops", loops), ("exposed_pads", exposed),
            ("models", models))}, "models_scope": scope, "overlapping_holes": len(data["overlapping_holes"]),
            "needs_input": needs}
        data["listing"] = _listing(data)
        if out_dir is not None and (lines or marked):
            data["files"] = [write_highlight(out_dir, {"ids": sorted(marked), "polylines": lines})]
        return data
    result = execute(VERSION, __file__, parameters, budgets, compute)
    if result["ok"] and needs:
        result.update(ok=False, completeness="incomplete", partial=result["data"], data=None,
                      errors=[{"path": "/assembly/" + n["input"], "reason": n["reason"]} for n in needs])
    return result


def _listing(data):
    out = []
    for e in data["envelopes"]:
        head = f"{e['kind']} {e['name']!r} at {e['ref']}: "
        out.append(head + e["state"])
        for o in e["obstacles"]:
            if o["state"] != "clear":
                height = "unknown" if o["height_mm"] is None else f"{o['height_mm']:g} mm"
                gap = f"{o['plan_distance_mm']:.4f} mm in plan view" if o["distance_mm"] is None \
                    else f"{o['distance_mm']:.4f} mm"
                out.append(f"{head}{o['state']} with {o['ref']} on {o['face']} ({o['field']} {height}): {gap}, "
                           f"clearance {e['clearance_mm']:g} mm, overlap {o['overlap_mm2']:.4f} mm2")
        if e["edge"] and e["edge"]["state"] == "conflict":
            out.append(f"{head}conflict with the board edge: {e['edge']['distance_mm']:.4f} mm, clearance "
                       f"{e['clearance_mm']:g} mm, overlap {e['edge']['overlap_mm2']:.4f} mm2")
        if e["contacts"] == []:
            out.append(f"{head}conflict, no copper pad of {e['ref']} under it on {e['face']}")
        elif e.get("missing_contacts"):
            out.append(f"{head}conflict, intended contacts not under it: {', '.join(e['missing_contacts'])}")
        if near := e.get("foreign_copper"):
            out.append(f"{head}other-net copper outside the contacts {near['distance_mm']:.4f} mm from contact "
                       f"{near['contact']} in plan view ({near['kind']} {near['id']}, net {near['net']!r}), "
                       "solder mask not considered")
    for limit in data["height_limits"]:
        head = f"height limit {limit['name']!r} on {limit['side']}, {limit['max_mm']:g} mm: "
        out.append(head + limit["state"])
        out += [f"{head}conflict with {o['ref']} ({o['field']} {o['height_mm']:g} mm)"
                for o in limit["obstacles"] if o["state"] == "conflict"]
    for loop in data["power_loops"]:
        measured = "" if loop["state"] != "measured" else (
            f", copper {loop['total_mm']:.4f} mm, {loop['vias']} vias, plan-view area {loop['area_mm2']:.4f} mm2")
        out.append(f"power loop {loop['name']!r}: {loop['state']}{measured}")
    out += [pcb_paste.line(row) for row in data["exposed_pads"]]
    for pair in data["overlapping_holes"]:
        names = " and ".join(f"{'via' if h['kind'] == 'via' else h['ref'] + '.' + (h['number'] or '-')} {h['id']} "
                             f"({'plated' if h['plated'] else 'non-plated'})" for h in pair["holes"])
        out.append(f"overlapping holes (information): {names}, {pair['area_mm2']:.4f} mm2 at "
                   f"({pair['pos'][0]:.4f}, {pair['pos'][1]:.4f})")
    scope = data["models_scope"]
    out.append(f"3D models of {scope['fitted']} fitted footprints: "
               + (", ".join(f"{n} {state}" for state, n in scope["states"].items()) or "none") + "; "
               + ("all listed" if "model_inventory" in data else "only exceptions listed"))
    for m in data.get("model_inventory", data["models"]):
        reasons = "; ".join([f["reason"] for f in m["files"]] or [
            r["model"] + ("" if r["visible"] else " (hidden, not checked)") for r in m.get("references", ())])
        out.append(f"3D model of {m['ref']} ({m['footprint']}): {m['state']}" + (f", {reasons}" if reasons else ""))
    return out + [f"needs input: {n['input']}: {n['reason']}" for n in data["needs_input"]]
