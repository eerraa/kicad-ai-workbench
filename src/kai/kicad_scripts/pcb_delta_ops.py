"""Execute a validated kai.pcb-delta/1 on a scratch board copy; run only by KiCad's Python.

    <KiCad python> pcb_delta_ops.py --board IN.kicad_pcb --source SOURCE.json --request REQUEST.json
        --out OUT.kicad_pcb --geometry AFTER.json --result RESULT.json

kailib.pcb_build owns every path, hash and the whole-delta validation (P8). REQUEST is
{"input_hashes": board/project/rules of IN and its sidecars, "delta": the delta with its
operations already in execution order}; SOURCE is the canonical geometry of IN that the
delta was validated against. This side checks again, before loading the board, that the
delta is valid for SOURCE (P1 contract) and that IN and its sidecars are the bound files,
then applies the operations in array order, by exact UUID only: refs are never selectors
here except for the unique reference the shared placement code takes. Only declared nets
are created. Any unknown target, ambiguous reference, non-rule-area or footprint-owned
zone, failed refill or failed save exits 2 before AFTER and RESULT are written. OUT is a new
board (never IN), saved without project settings, reloaded and extracted (saved fills, the
source tolerance) into AFTER; RESULT lists the generated UUIDs by operation index.
"""
import argparse
import hashlib
import json
import os
import sys
import uuid

import pcbnew

from kicad_ops import (_item_key, _write_json_new, apply_placements, collect_sync_meta, emit, load_template,
                       to_nm)
from pcb_geometry_ops import extract_geometry
import os as _kai_os, sys as _kai_sys
_KAI_PKG_PARENT = _kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.abspath(__file__))))
if _KAI_PKG_PARENT not in _kai_sys.path:
    _kai_sys.path.insert(0, _KAI_PKG_PARENT)
from kai.kicad_backend import swig_runtime
from kai.pcb_contract import validate_delta

swig_runtime.configure_headless()


class DeltaError(ValueError):
    """The board does not hold what the validated delta addresses; nothing is saved."""


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _hashes(board_path):
    """board/project/rules SHA-256 of a board file and the sidecars KiCad loads with it (absent: None)."""
    stem = os.path.splitext(board_path)[0]
    out = {"board": _sha256(board_path)}
    for role, suffix in (("project", ".kicad_pro"), ("rules", ".kicad_dru")):
        out[role] = _sha256(stem + suffix) if os.path.exists(stem + suffix) else None
    return out


def _bound(actual, expected, what):
    for role, digest in expected.items():
        if actual[role] != (digest.lower() if digest else None):
            raise DeltaError(f"{what} {role} hash differs from the validated binding")


def _point(xy):
    return pcbnew.VECTOR2I(to_nm(xy[0]), to_nm(xy[1]))


def _ring(points):
    return points[:-1] if points[0] == points[-1] else points


def _replace_outline(zone, polygons):
    """Rewrite a rule area's own outline in place (no ownership transfer through SWIG)."""
    outline = zone.Outline()
    outline.RemoveAllContours()
    for polygon in polygons:
        index = outline.NewOutline()
        for x, y in _ring(polygon["outer"]):
            outline.Append(to_nm(x), to_nm(y), index)
        for hole in polygon["holes"]:
            hole_index = outline.NewHole(index)
            for x, y in _ring(hole):
                outline.Append(to_nm(x), to_nm(y), index, hole_index)


def _via_type(kind, span, enabled):
    if kind == "through":
        return pcbnew.VIATYPE_THROUGH
    if kind == "micro":
        return pcbnew.VIATYPE_MICROVIA
    return pcbnew.VIATYPE_BLIND if enabled[0] in span or enabled[-1] in span else pcbnew.VIATYPE_BURIED


def _set_footprint_flags(fp, flags):
    if "dnp" in flags:
        fp.SetDNP(bool(flags["dnp"]))
    if "exclude_from_bom" in flags:
        fp.SetExcludedFromBOM(bool(flags["exclude_from_bom"]))
    if "exclude_from_pos_files" in flags:
        fp.SetExcludedFromPosFiles(bool(flags["exclude_from_pos_files"]))
    if "board_only" in flags:
        fp.SetBoardOnly(bool(flags["board_only"]))


def _set_footprint_field(fp, key, value):
    """Update an existing field in place (preserving UUID/visibility/pos) or add a hidden user field.

    Returns the newly generated field UUID if a new PCB_FIELD was created, else None.
    """
    if fp.HasField(key):
        fp.GetField(key).SetText(value)
        return None
    field = pcbnew.PCB_FIELD(fp, pcbnew.FIELD_T_USER, key)
    field.SetText(value)
    field.SetVisible(False)
    fp.Add(field)
    return _item_key(field)


def apply_delta(board, delta, *, addition_ids=None):
    """Apply the operations in array order in memory; return generated UUID entries by op index."""
    addition_ids = {} if addition_ids is None else addition_ids
    if addition_ids:
        identities = set()
        items = [board, *board.GetFootprints(), *board.GetTracks(), *board.Zones(),
                 *board.GetDrawings(), *board.Groups()]
        for fp in board.GetFootprints():
            items.extend([*fp.Pads(), *fp.GraphicalItems(), *fp.GetFields(), *fp.Zones(), *fp.Groups()])
        for item in items:
            identity = _item_key(item).lower()
            if identity in identities:
                raise DeltaError("duplicate existing native UUID " + identity)
            identities.add(identity)
        for index, identity in addition_ids.items():
            if (not index.isdecimal() or str(int(index)) != index or int(index) >= len(delta["operations"])
                    or delta["operations"][int(index)]["op"] not in ("add_segment", "add_via")):
                raise DeltaError("invalid addition operation index")
            if not isinstance(identity, str) or str(uuid.UUID(identity)) != identity.lower():
                raise DeltaError("full addition UUID required")
            if identity.lower() in identities:
                raise DeltaError("addition UUID already exists: " + identity)
            identities.add(identity.lower())
        expected = {str(i) for i, op in enumerate(delta["operations"]) if op["op"] in ("add_segment", "add_via")}
        if set(addition_ids) != expected:
            raise DeltaError("every addition must have an exported UUID")
    layers = {pcbnew.LSET.Name(l): l for l in board.GetEnabledLayers().CuStack()}
    enabled = list(layers)
    footprints = {_item_key(f).lower(): f for f in board.GetFootprints()}
    refs = {}
    for fp in footprints.values():
        refs[fp.GetReference()] = refs.get(fp.GetReference(), 0) + 1
    pads = {_item_key(p).lower(): p for f in footprints.values() for p in f.Pads()}
    tracks = {_item_key(t).lower(): t for t in board.GetTracks()}
    zones = {_item_key(z).lower(): z for z in board.Zones()}  # board-owned zones only
    for name in delta["new_nets"]:
        if board.FindNet(name) is not None:
            raise DeltaError(f"declared new net already exists: {name!r}")
        board.Add(pcbnew.NETINFO_ITEM(board, name))

    def net(name):
        found = board.FindNet(name)
        if found is None:
            raise DeltaError(f"unknown net {name!r}")
        return found

    def target(table, uid, what):
        item = table.get(uid.lower())
        if item is None:
            raise DeltaError(f"{what} {uid} is not on the board")
        return item

    generated = []
    for index, op in enumerate(delta["operations"]):
        name = op["op"]
        if name == "remove":
            uid = op["id"].lower()
            item = tracks.pop(uid) if uid in tracks else zones.pop(uid) if uid in zones else None
            if item is None:
                raise DeltaError(f"copper {op['id']} is not a board track, via or zone")
            if item.GetClass() == "ZONE" and item.GetIsRuleArea():
                raise DeltaError(f"{op['id']} is a rule area, not copper")
            # Remove() leaves KiCad 10's SWIG returning untyped objects afterwards; Delete() does not.
            swig_runtime.delete_item(board, item)
        elif name == "instantiate_footprint":
            item = op["item"]
            fp, fault = load_template(item["pretty_dir"], item["fp_name"], item["mod_sha256"])
            if fp is None:
                raise DeltaError(f"{fault}: {item['fp_name']} in {item['pretty_dir']}")
            fp.SetFPIDAsString(item["fpid"])
            fp.SetPath(pcbnew.KIID_PATH(item["path"]))
            if "sheetname" in item and hasattr(fp, "SetSheetname"):
                fp.SetSheetname(item["sheetname"])
            if "sheetfile" in item and hasattr(fp, "SetSheetfile"):
                fp.SetSheetfile(item["sheetfile"])
            fp.SetReference(item["ref"])
            fp.SetValue(item["value"])
            fp.SetPosition(_point(item["pos"]))
            # KiCad 10 C++ requires board.Add(fp) BEFORE Flip so GetBoard() is non-null.
            board.Add(fp)
            if item["side"] == "B" and not fp.IsFlipped():
                fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            fp.SetOrientationDegrees(item["rotation"])
            _set_footprint_flags(fp, item["flags"])
            for fk, fv in item["fields"].items():
                _set_footprint_field(fp, fk, fv)
            pad_nets = item["pad_nets"]
            pad_nc_nets = item.get("pad_nc_nets") or {}
            pad_pins = item.get("pad_pins") or {}
            copper_ids = set(layers.values())
            # pad_nc_nets lists the net of every copper pad with that number, in the pad order of the template file.
            nc_pads = {num: [] for num in pad_nc_nets}
            for pad in fp.Pads():
                num = pad.GetNumber()
                is_copper = any(pad.IsOnLayer(lid) for lid in copper_ids)
                if is_copper and num in pad_nc_nets:
                    nc_pads[num].append(pad)
                elif is_copper and num in pad_nets:
                    pad.SetNet(net(pad_nets[num]))
                if num in pad_pins:
                    pinfo = pad_pins[num]
                    if hasattr(pad, "SetPinFunction"):
                        pad.SetPinFunction(pinfo["function"])
                    if hasattr(pad, "SetPinType"):
                        pad.SetPinType(pinfo["type"])
            for num, names in pad_nc_nets.items():
                if len(names) != len(nc_pads[num]):
                    raise DeltaError(f"pad_nc_nets of {item['ref']}.{num} lists {len(names)} nets for "
                                     f"{len(nc_pads[num])} copper pads")
                for pad, name in zip(nc_pads[num], names):
                    pad.SetNet(net(name))
            fp_uid = _item_key(fp)
            footprints[fp_uid.lower()] = fp
            refs[item["ref"]] = refs.get(item["ref"], 0) + 1
            for pad in fp.Pads():
                pads[_item_key(pad).lower()] = pad
            child_pads = [_item_key(p) for p in fp.Pads()]
            child_zones = [_item_key(z) for z in fp.Zones()]
            child_graphics = [
                _item_key(g)
                for g in list(fp.GraphicalItems()) + list(fp.GetFields())
                if any(g.IsOnLayer(lid) for lid in copper_ids)
                and (g.GetClass() == "PCB_SHAPE" or (g.GetClass() in ("PCB_TEXT", "PCB_FIELD") and g.IsVisible()))
            ]
            field_ids = {f.GetName(): _item_key(f) for f in fp.GetFields()}
            generated.append({
                "op": index, "id": fp_uid,
                "geometry_ids": [fp_uid, *child_pads, *child_zones, *child_graphics],
                "pad_ids": child_pads, "field_ids": field_ids,
            })
        elif name == "placement":
            fp = target(footprints, op["id"], "footprint")
            ref = fp.GetReference()
            if refs[ref] != 1:
                raise DeltaError(f"footprint reference {ref!r} is not unique")
            placed = apply_placements(board, {ref: op["value"]})
            if "unknown_refs" in placed:
                raise DeltaError(f"placement refused: {json.dumps(placed)}")
        elif name == "reference_text":
            text = target(footprints, op["id"], "footprint").Reference()
            text.SetPosition(_point(op["pos"]))
            text.SetTextAngle(pcbnew.EDA_ANGLE(op["rotation"], pcbnew.DEGREES_T))
        elif name == "footprint_value":
            target(footprints, op["id"], "footprint").SetValue(op["value"])
        elif name == "footprint_fields":
            fp = target(footprints, op["id"], "footprint")
            created_fields = {}
            for fk, fv in op["set"].items():
                new_uid = _set_footprint_field(fp, fk, fv)
                if new_uid is not None:
                    created_fields[fk] = new_uid
            for fk in op["remove"]:
                if fp.HasField(fk):
                    swig_runtime.delete_item(fp, fp.GetField(fk))
            if created_fields:
                generated.append({"op": index, "id": None, "field_ids": created_fields})
        elif name == "footprint_flags":
            _set_footprint_flags(target(footprints, op["id"], "footprint"), op["flags"])
        elif name in ("footprint_meta", "footprint_link"):
            fp = target(footprints, op["id"], "footprint")
            if name == "footprint_link":
                paths = {f.GetPath().AsString().lower() for f in footprints.values()}
                if fp.GetPath().AsString().strip("/") or op["path"].lower() in paths:
                    raise DeltaError(f"footprint {op['id']} or another one already has a schematic link")
                fp.SetPath(pcbnew.KIID_PATH(op["path"]))
            if hasattr(fp, "SetSheetname"):
                fp.SetSheetname(op["sheetname"])
            if hasattr(fp, "SetSheetfile"):
                fp.SetSheetfile(op["sheetfile"])
        elif name == "footprint_fpid":
            fp = target(footprints, op["id"], "footprint")
            if fp.GetFPIDAsString() != op["from_fpid"]:
                raise DeltaError(
                    f"footprint {op['id']} FPID is {fp.GetFPIDAsString()!r}, expected {op['from_fpid']!r}"
                )
            fp.SetFPIDAsString(op["fpid"])
        elif name in ("rule_area_translate", "rule_area_replace"):
            zone = target(zones, op["id"], "board zone")
            if not zone.GetIsRuleArea():
                raise DeltaError(f"zone {op['id']} is not a rule area")
            if name == "rule_area_translate":
                zone.Move(_point(op["offset"]))
            else:
                _replace_outline(zone, op["outline"])
        elif name == "pad_net":
            target(pads, op["id"], "pad").SetNet(net(op["net"]))
        elif name == "track_net":
            track = target(tracks, op["id"], "track")
            if track.GetClass() not in ("PCB_TRACK", "PCB_ARC"):
                raise DeltaError(f"{op['id']} is not a track")
            track.SetNet(net(op["net"]))
        elif name == "add_segment":
            item = op["item"]
            track = pcbnew.PCB_ARC(board) if item["kind"] == "arc" else pcbnew.PCB_TRACK(board)
            if str(index) in addition_ids:
                track.SetUuid(pcbnew.KIID(addition_ids[str(index)]))
            track.SetStart(_point(item["start"]))
            track.SetEnd(_point(item["end"]))
            if item["kind"] == "arc":
                track.SetMid(_point(item["mid"]))
            track.SetWidth(to_nm(item["width"]))
            track.SetLayer(layers[item["layer"]])
            track.SetNet(net(item["net"]))
            board.Add(track)
            generated.append({"op": index, "id": _item_key(track)})
        elif name == "add_via":
            item = op["item"]
            via = pcbnew.PCB_VIA(board)
            if str(index) in addition_ids:
                via.SetUuid(pcbnew.KIID(addition_ids[str(index)]))
            via.SetPosition(_point(item["pos"]))
            via.SetViaType(_via_type(item["kind"], item["layers"], enabled))
            via.SetLayerPair(layers[item["layers"][0]], layers[item["layers"][-1]])
            via.SetWidth(to_nm(item["diameter"]))
            via.SetDrill(to_nm(item["drill"]))
            via.SetNet(net(item["net"]))
            board.Add(via)
            generated.append({"op": index, "id": _item_key(via)})
        elif name == "refill":
            # Copper only: the geometry, and so the reported changes, hold no fill of a technical layer.
            fill, kept = pcbnew.ZONES(), []
            for zone in [*board.Zones(), *(z for fp in board.GetFootprints() for z in fp.Zones())]:
                if zone.IsOnCopperLayer():
                    fill.append(zone)
                    kept += [(zone, layer, pcbnew.SHAPE_POLY_SET(zone.GetFilledPolysList(layer)))
                             for layer in zone.GetLayerSet().Seq() if not pcbnew.IsCopperLayer(layer)]
            board.BuildConnectivity()
            if not pcbnew.ZONE_FILLER(board).Fill(fill):
                raise DeltaError("KiCad zone refill failed")
            for zone, layer, saved in kept:
                zone.SetFilledPolysList(layer, saved)
        else:
            raise DeltaError(f"unknown operation {name!r}")
    return generated


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--board", "--source", "--request", "--out", "--geometry", "--result"):
        p.add_argument(name, required=True)
    p.add_argument("--meta-out")
    args = p.parse_args(argv)
    try:
        with open(args.request, encoding="utf-8") as fh:
            request = json.load(fh)
        with open(args.source, encoding="utf-8") as fh:
            source = json.load(fh)
        allow_missing_outline = bool(request.get("allow_missing_outline", False))
        if allow_missing_outline:
            outline_safe = {"instantiate_footprint", "footprint_value", "footprint_fields",
                            "footprint_flags", "footprint_meta", "footprint_link", "pad_net"}
            if any(op.get("op") not in outline_safe for op in (request.get("delta") or {}).get("operations", [])):
                raise DeltaError("allow_missing_outline is permitted only for footprint/metadata/pad-net sync ops")
        delta = validate_delta(request["delta"], source, input_hashes=request["input_hashes"],
                               allow_missing_outline=allow_missing_outline)
        if os.path.lexists(args.out):
            raise DeltaError("output board already exists")
        _bound(_hashes(args.board), request["input_hashes"], "input")
        board = swig_runtime.load_board(pcbnew, args.board)
        generated = apply_delta(board, delta, addition_ids=request.get("addition_ids"))
        if not swig_runtime.save_board(pcbnew, args.out, board, skip_settings=True):
            raise DeltaError("SaveBoard failed")
        hashes = _hashes(args.out)
        _bound(hashes, {"project": request["input_hashes"]["project"], "rules": request["input_hashes"]["rules"]},
               "output sidecar")
        after = swig_runtime.load_board(pcbnew, args.out)
        geometry = extract_geometry(after, input_hashes=hashes, fills="saved",
                                    tolerance=source["provenance"]["tolerance"])
        _write_json_new(args.geometry, geometry, indent=1)
        if args.meta_out:
            _write_json_new(args.meta_out, collect_sync_meta(after), indent=1)
        _write_json_new(args.result, {"generated": generated})
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"pcb-delta: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    emit({"generated": len(generated), "out": args.out})
    return 0


if __name__ == "__main__":
    sys.exit(main())
