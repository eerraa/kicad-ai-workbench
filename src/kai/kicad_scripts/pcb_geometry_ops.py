"""Canonical geometry extraction, imported only by KiCad's Python.

No board is saved. Polygon rings are in the absolute board frame (mm, y down);
curves are polygonized by KiCad at the recorded tolerance, ERROR_INSIDE.
Drills are subtracted from pad/via copper; intrinsic custom-pad holes survive.
Zones and artwork on technical layers only (mask, paste, silkscreen) are left out.
"""
import json
import pcbnew

from kicad_ops import _item_key, _mm, _write_json_new, _xy, collect_facts, load_template
import os as _kai_os, sys as _kai_sys
_KAI_PKG_PARENT = _kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.abspath(__file__))))
if _KAI_PKG_PARENT not in _kai_sys.path:
    _kai_sys.path.insert(0, _KAI_PKG_PARENT)
from kai.kicad_backend import swig_runtime
from kai.pcb_contract import ContractError, validate_geometry
from kai.pcb_snapshot import validate_request

swig_runtime.configure_headless()


def polygons(poly):
    """Normalize both native holes and slit-connected fills/custom pads.

    KiCad Simplify preserves native holes and resolves fractures; Unfracture
    alone would discard hole contours already present in a native polygon set.
    """
    poly = pcbnew.SHAPE_POLY_SET(poly)
    poly.Simplify()

    def ring(chain):
        return [_xy(chain.CPoint(j)) for j in range(chain.PointCount())]

    return [{"outer": ring(poly.Outline(i)),
             "holes": [ring(poly.Hole(i, j)) for j in range(poly.HoleCount(i))]}
            for i in range(poly.OutlineCount())]


def _copper(item, layers, tolerance):
    hole = None
    if item.GetClass() == "PAD" and item.HasHole():
        hole = pcbnew.SHAPE_POLY_SET()
        item.TransformHoleToPolygon(hole, 0, tolerance, pcbnew.ERROR_INSIDE)
    elif item.GetClass() == "PCB_VIA":
        hole = pcbnew.SHAPE_POLY_SET()
        pcbnew.SHAPE_CIRCLE(item.GetPosition(), item.GetDrillValue() // 2).TransformToPolygon(
            hole, tolerance, pcbnew.ERROR_INSIDE)
    out = {}
    for name, layer in layers:
        poly = pcbnew.SHAPE_POLY_SET()
        if item.FlashLayer(layer):
            item.TransformShapeToPolygon(poly, layer, 0, tolerance, pcbnew.ERROR_INSIDE)
            if hole is not None:
                poly.BooleanSubtract(hole)
        out[name] = polygons(poly)
    return out


def extract_geometry(board, *, input_hashes, fills="saved", tolerance=0.005, simulated_removals=()):
    """Return kai.pcb-geometry/1, retaining explicit unsupported diagnostics.

    ``board`` is command-owned: removals/refills mutate only this in-memory
    instance. Saved fills predate simulated removals; refilled fills follow them.
    Only exact track/via UUIDs may be removed. No prefixes or missing IDs.
    Pad/via copper_by_fill keeps both states; copper selects saved for saved
    mode, refilled for refill/both. Non-copper pads have their own collection.
    """
    validate_request(input_hashes=input_hashes, fills=fills, tolerance=tolerance,
                     simulated_removals=simulated_removals)
    copper = [(pcbnew.LSET.Name(l), l) for l in board.GetEnabledLayers().CuStack()]
    layer_ids = {l for _, l in copper}
    groups = list(board.Groups())
    for footprint in board.GetFootprints():
        groups.extend(footprint.Groups())
    group_ids = {_item_key(item): _item_key(group) for group in groups for item in group.GetItems()}

    def state(item):
        # GetParentGroup exposes EDA_GROUP, whose SWIG interface has no UUID.
        return {"locked": bool(item.IsLocked()), "group": group_ids.get(_item_key(item))}

    error = pcbnew.FromMM(tolerance)
    board.GetDesignSettings().m_MaxError = error
    tracks = {_item_key(t).lower(): t for t in board.GetTracks()}
    missing = set(u.lower() for u in simulated_removals) - tracks.keys()
    if missing:
        raise ContractError("/simulated_removals", "unknown track/via UUIDs: " + ", ".join(sorted(missing)))
    zones = {_item_key(z): (z, None) for z in board.Zones()}
    for fp in board.GetFootprints():
        zones.update({_item_key(z): (z, _item_key(fp)) for z in fp.Zones()})

    def zone_fill(z):
        return {name: polygons(z.GetFilledPolysList(layer))
                for name, layer in copper
                if z.IsOnLayer(layer) and z.HasFilledPolysForLayer(layer)} if not z.GetIsRuleArea() else {}

    saved = {uid: zone_fill(z) for uid, (z, _) in zones.items()} if fills != "refill" else {}
    saved_copper = {}
    if fills != "refill":
        items = [p for fp in board.GetFootprints() for p in fp.Pads()]
        items.extend(t for t in tracks.values() if t.GetClass() == "PCB_VIA")
        saved_copper = {_item_key(item): _copper(item, [(n, l) for n, l in copper if item.IsOnLayer(l)], error)
                        for item in items}
    for uid in simulated_removals:
        swig_runtime.delete_item(board, tracks.pop(uid.lower()))

    if fills != "saved":
        refill_zones = pcbnew.ZONES()
        for zone, _ in zones.values():
            refill_zones.append(zone)
        board.BuildConnectivity()
        if not pcbnew.ZONE_FILLER(board).Fill(refill_zones):
            raise RuntimeError("KiCad zone refill failed")

    def copper_record(item, layers):
        uid = _item_key(item)
        current = saved_copper[uid] if fills == "saved" else _copper(item, layers, error)
        return {"copper": current,
                "copper_by_fill": {"saved": saved_copper.get(uid),
                                   "refilled": current if fills != "saved" else None}}

    facts = collect_facts(board, board.GetFileName())
    fp_facts = {f["id"]: f for f in facts["footprints"]}
    pad_facts = {p["id"]: p for f in facts["footprints"] for p in f["pads"]}
    track_facts = {t["id"]: t for t in facts["tracks"]}
    out = {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": input_hashes, "kicad_version": pcbnew.Version(),
                       "tolerance": _mm(error), "fill_mode": fills,
                       "simulated_removals": [u.lower() for u in simulated_removals]},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": [n for n, _ in copper], "nets": sorted(set(facts["nets"]) | {""}),
        "outline": [], "footprints": [], "pads": [], "tracks": [], "vias": [],
        "zones": [], "non_copper_pads": [], "copper_graphics": [], "unsupported": [],
    }

    def unsupported(item, kind, reason):
        out["unsupported"].append({"id": _item_key(item) if item is not None else None,
                                   "kind": kind, "reason": reason})

    outline = pcbnew.SHAPE_POLY_SET()
    if board.GetBoardPolygonOutlines(outline, False) and outline.OutlineCount():
        out["outline"] = polygons(outline)
    else:
        unsupported(None, "outline", "board outline is missing or invalid")

    for fp in board.GetFootprints():
        fact = fp_facts[_item_key(fp)]
        fp.BuildCourtyardCaches()
        courtyards = {name: polygons(fp.GetCourtyard(layer))
                     for name, layer in (("F.CrtYd", pcbnew.F_CrtYd), ("B.CrtYd", pcbnew.B_CrtYd))}
        if error < 5000 and any(courtyards.values()):
            unsupported(fp, "courtyards", "KiCad courtyard cache has a fixed 0.005 mm inset exceeding tolerance")
            courtyards = {}
        text = fp.Reference()
        out["footprints"].append({
            "id": fact["id"], "ref": fact["ref"], "pos": fact["pos"],
            "rotation": fact["rot"], "side": "B" if fp.IsFlipped() else "F",
            "courtyards": courtyards,
            "reference_text": {"pos": _xy(text.GetPosition()), "rotation": text.GetTextAngle().AsDegrees(),
                               "layer": pcbnew.LSET.Name(text.GetLayer())},
            **state(fp),
        })
        for pad in fp.Pads():
            pf = pad_facts[_item_key(pad)]
            layers = [(n, l) for n, l in copper if pad.IsOnLayer(l)]
            if pf["type"] not in ("smd", "connect", "thru_hole", "np_thru_hole"):
                unsupported(pad, "pads", "unsupported physical pad type: " + pf["type"])
                continue
            non_copper = not layers and pf["type"] in ("smd", "connect") and not pad.HasHole()
            technical = [pcbnew.LSET.Name(l) for l in pad.GetLayerSet().Seq()]
            if not layers and (not non_copper or not technical or any(n.endswith(".Cu") for n in technical)):
                unsupported(pad, "pads", "pad has no enabled copper layers and is not a technical-layer-only pad")
                continue
            drill = None
            if pad.HasHole():
                drill = {"shape": "slot" if pf["drill_shape"] == "oval" else "circle",
                         "size": pf["drill"], "pos": pf["pos"], "rotation": pad.GetOrientationDegrees()}
            rec = {
                "id": pf["id"], "footprint": fact["id"], "number": pf["number"], "net": pf["net"],
                "pos": pf["pos"], "rotation": pad.GetOrientationDegrees(), "kind": pf["type"],
                "plated": pf["type"] == "thru_hole", "layers": [n for n, _ in layers],
                "drill": drill,
                "clearance": {"pad": pf["clearance"], "footprint": fact["clearance"]}, **state(pad),
            }
            if non_copper:
                rec.update(copper={}, technical_layers=technical)
                out["non_copper_pads"].append(rec)
            else:
                rec.update(copper_record(pad, layers))
                out["pads"].append(rec)

    via_types = {pcbnew.VIATYPE_THROUGH: "through", pcbnew.VIATYPE_BLIND: "blind_buried",
                 pcbnew.VIATYPE_BURIED: "blind_buried", pcbnew.VIATYPE_MICROVIA: "micro"}
    for item in board.GetTracks():
        uid, cls = _item_key(item), item.GetClass()
        if cls in ("PCB_TRACK", "PCB_ARC"):
            fact = track_facts[uid]
            if item.GetLayer() not in layer_ids:
                unsupported(item, "tracks", "track is not on enabled copper")
                continue
            out["tracks"].append({**{k: v for k, v in fact.items() if k != "outside_mm2"},
                                  "layer": pcbnew.LSET.Name(item.GetLayer()), **state(item)})
        elif cls == "PCB_VIA":
            kind = via_types.get(item.GetViaType())
            if kind is None:
                unsupported(item, "vias", "unknown physical via type")
                continue
            enabled = [l for _, l in copper]
            top, bottom = item.TopLayer(), item.BottomLayer()
            if top not in enabled or bottom not in enabled:
                unsupported(item, "vias", "via endpoints are not enabled copper layers")
                continue
            layers = copper[enabled.index(top):enabled.index(bottom) + 1]
            out["vias"].append({
                "id": uid, "net": item.GetNetname(), "pos": _xy(item.GetPosition()), "kind": kind,
                "layers": [n for n, _ in layers], "diameter": _mm(swig_runtime.via_width(item, top)),
                "drill": _mm(swig_runtime.via_drill(item)), **copper_record(item, layers), **state(item),
            })
        else:
            unsupported(item, "tracks", "unsupported KiCad track class: " + cls)

    for uid, (zone, owner) in zones.items():
        layers = [n for n, l in copper if zone.IsOnLayer(l)]
        if not layers:
            if zone.IsOnCopperLayer():
                unsupported(zone, "zones", "zone has no enabled copper layer")
            continue
        out["zones"].append({
            "id": uid, "footprint": owner, "name": zone.GetZoneName(), "net": zone.GetNetname(), "layers": layers,
            "outline": polygons(zone.Outline()), "rule_area": bool(zone.GetIsRuleArea()),
            "rules": {"tracks": bool(zone.GetDoNotAllowTracks()), "vias": bool(zone.GetDoNotAllowVias()),
                      "pads": bool(zone.GetDoNotAllowPads()), "copperpour": bool(zone.GetDoNotAllowZoneFills()),
                      "footprints": bool(zone.GetDoNotAllowFootprints())},
            "fills": {"saved": saved.get(uid) if fills != "refill" else None,
                      "refilled": zone_fill(zone) if fills != "saved" else None}, **state(zone),
        })

    drawings = list(board.GetDrawings())
    for fp in board.GetFootprints():
        drawings.extend(fp.GraphicalItems())
        drawings.extend(fp.GetFields())
    for item in drawings:
        if any(item.IsOnLayer(layer) for _, layer in copper):
            cls = item.GetClass()
            if cls not in ("PCB_SHAPE", "PCB_TEXT", "PCB_FIELD"):
                unsupported(item, "copper_graphics", "exact copper artwork conversion is not supported for " + cls)
                continue
            if cls != "PCB_SHAPE" and not item.IsVisible():
                continue
            poly = pcbnew.SHAPE_POLY_SET()
            try:
                if cls == "PCB_SHAPE":
                    item.TransformShapeToPolygon(poly, item.GetLayer(), 0, error, pcbnew.ERROR_INSIDE)
                else:
                    # The shape API returns text bounds; the text API renders
                    # glyphs and, for knockout, subtracts them from the background.
                    item.TransformTextToPolySet(poly, 0, error, pcbnew.ERROR_INSIDE)
                shape = polygons(poly)
            except (RuntimeError, NotImplementedError) as exc:
                unsupported(item, "copper_graphics", f"cannot polygonize {cls}: {exc}")
                continue
            owner = item.GetParentFootprint()
            out["copper_graphics"].append({
                "id": _item_key(item), "footprint": _item_key(owner) if owner else None,
                "kind": "shape" if cls == "PCB_SHAPE" else "text",
                "layer": pcbnew.LSET.Name(item.GetLayer()),
                "net": item.GetNetname() if cls == "PCB_SHAPE" else "",
                "polygons": shape, **state(item),
            })
        if item.GetLayer() in (pcbnew.F_CrtYd, pcbnew.B_CrtYd):
            owner = item.GetParentFootprint()
            if owner and not owner.GetCourtyard(item.GetLayer()).OutlineCount():
                unsupported(item, "courtyards", "footprint courtyard is not a closed valid outline")
    return validate_geometry(out, required_kinds=())


def cmd_geometry(args):
    """Internal kicad_ops command. The .venv orchestrator owns paths and hashes."""
    with open(args.request, encoding="utf-8") as fh:
        request = json.load(fh)
    validate_request(**request)
    board = swig_runtime.load_board(pcbnew, args.board)
    geometry = extract_geometry(board, **request)
    _write_json_new(args.out, geometry, indent=1)
    return 0


def cmd_template_pads(args):
    """The canonical pads of library footprints as this board's layers make them, per template SHA-256 and in the pad
    order of the file, which is the order pcb_delta_ops gives them nets in."""
    with open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    board = pcbnew.BOARD()
    board.SetEnabledLayers(swig_runtime.load_board(pcbnew, args.board).GetEnabledLayers())
    owners = {}
    for template in spec["templates"]:
        fp, fault = load_template(template["pretty_dir"], template["fp_name"], template["mod_sha256"])
        if fp is None:
            raise RuntimeError(f"{fault}: {template['fp_name']} in {template['pretty_dir']}")
        fp.SetReference(template["fp_name"])
        board.Add(fp)
        owners[_item_key(fp)] = template["mod_sha256"]
    # Nothing here is a file to bind: the hashes only complete the snapshot's provenance.
    geometry = extract_geometry(board, input_hashes={"board": "0" * 64, "project": None, "rules": None},
                                tolerance=spec["tolerance"])
    pads = {sha: [] for sha in owners.values()}
    for pad in geometry["pads"]:
        pads[owners[pad["footprint"]]].append(pad)
    _write_json_new(args.out, {"pads": pads})
    return 0
