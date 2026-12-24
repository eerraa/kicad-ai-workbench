"""KiCad's own rule evaluation for the grid router; run only by KiCad's Python.

    <KiCad python> pcb_rule_ops.py --board IN.kicad_pcb --request REQUEST.json --out OUT.json

kailib.pcb_route owns every path and hash. IN is a private copy of a board with its .kicad_pro and WITHOUT its
.kicad_dru, so the DRC engine KiCad builds while loading it holds only the implicit rules (board setup minimums,
netclasses, keepouts) and BOARD_CONNECTED_ITEM.GetOwnClearance(layer) is KiCad's own implicit evaluation for one
item: the item's clearance override (pad or footprint local clearance, raised to the board minimum) when it has
one, else max(its netclass clearance, its local clearance, the board minimum clearance). For two items without
custom rules KiCad's DRC requires the larger override when either has one, else the larger of both values
(drc_engine.cpp EvalRules, KiCad 10.0.7); custom .kicad_dru rules are evaluated by kailib.pcb_route itself.
REQUEST = {"input_hashes": {"board", "project"}, "nets": [net], "layers": [copper layer], "tolerance": mm}:
temporary tracks and through vias of every listed net on every listed layer give the router's own items' values.
OUT lists the board setup minimums (mm), every net's effective netclass (NET_SETTINGS.GetEffectiveNetClass), and
for every copper item by UUID: KiCad class, net, own clearance per copper layer, clearance override and local
clearance, pad attribute, plating, via type and owning footprint's reference: the properties custom rule
conditions read. OUT["edges"] holds what KiCad's edge and physical clearance tests use beyond the board outline
(drc_test_provider_edge_clearance.cpp and _physical_clearance.cpp, KiCad 10.0.7): "stroke_max", the widest
Edge.Cuts stroke (physical clearance measures from the stroked shape, edge clearance from its centreline), and
"margins": every Margin shape [{"id", "footprint": owning reference or null, "polygons"}], drawn with its stroke
as KiCad's edge clearance test sees it, polygonized at the request's tolerance with the error inside (as P2).
"""
import argparse
import hashlib
import json
import os
import sys

import pcbnew

from kicad_ops import _item_key, _write_json_new, emit
from pcb_geometry_ops import polygons
import os as _kai_os, sys as _kai_sys
_KAI_PKG_PARENT = _kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.abspath(__file__))))
if _KAI_PKG_PARENT not in _kai_sys.path:
    _kai_sys.path.insert(0, _KAI_PKG_PARENT)
from kai.kicad_backend import swig_runtime
from kai.library import parse_sexpr, _children

swig_runtime.configure_headless()


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _mm(nm):
    return None if nm is None else round(nm / 1e6, 9)


PAD_ATTRIB = {pcbnew.PAD_ATTRIB_PTH: "thru_hole", pcbnew.PAD_ATTRIB_SMD: "smd", pcbnew.PAD_ATTRIB_CONN: "connect",
              pcbnew.PAD_ATTRIB_NPTH: "np_thru_hole"}
VIA_TYPE = {pcbnew.VIATYPE_THROUGH: "through", pcbnew.VIATYPE_BLIND: "blind", pcbnew.VIATYPE_BURIED: "buried",
            pcbnew.VIATYPE_MICROVIA: "micro"}


def _netclass(settings, net):
    nc = settings.GetEffectiveNetClass(net)

    def value(has, get):
        return _mm(get()) if has() and get() > 0 else None
    return {"name": nc.GetName(), "clearance": value(nc.HasClearance, nc.GetClearance),
            "track_width": value(nc.HasTrackWidth, nc.GetTrackWidth),
            "via_diameter": value(nc.HasViaDiameter, nc.GetViaDiameter),
            "via_drill": value(nc.HasViaDrill, nc.GetViaDrill)}


def _item(item, copper, owner, net_tie_pad_groups=(), footprint_uuid=None):
    """Texts are not connected items: no netclass, override or local clearance of their own takes part."""
    connected = hasattr(item, "GetOwnClearance")
    own = {name: _mm(item.GetOwnClearance(layer)) for name, layer in copper
           if connected and item.IsOnLayer(layer)}
    override = item.GetClearanceOverrides(None) if connected else None
    local = item.GetLocalClearance() if connected else None
    rec = {"class": item.GetClass(), "net": item.GetNetname() if connected else "", "own": own,
           "connected": connected, "override": None if override is None else _mm(override),
           "local": None if local is None else _mm(local), "footprint": owner, "footprint_uuid": footprint_uuid,
           "net_tie_pad_groups": list(net_tie_pad_groups)}
    if item.GetClass() == "PAD":
        rec["attribute"] = PAD_ATTRIB.get(item.GetAttribute(), "unknown")
    if item.GetClass() == "PCB_VIA":
        rec["via_type"] = VIA_TYPE.get(item.GetViaType(), "unknown")
    return rec


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--board", "--request", "--out"):
        p.add_argument(name, required=True)
    args = p.parse_args(argv)
    try:
        with open(args.request, encoding="utf-8") as fh:
            request = json.load(fh)
        stem = os.path.splitext(args.board)[0]
        if os.path.exists(stem + ".kicad_dru"):
            raise ValueError("the board copy must not have a .kicad_dru: custom rules are evaluated elsewhere")
        actual = {"board": _sha256(args.board),
                  "project": _sha256(stem + ".kicad_pro") if os.path.exists(stem + ".kicad_pro") else None}
        for role, digest in request["input_hashes"].items():
            if actual[role] != digest:
                raise ValueError(f"{role} hash differs from the bound input")
        board = swig_runtime.load_board(pcbnew, args.board)
        # KiCad's Python binding exposes GetNetTiePadGroups as an opaque SwigPyObject.
        # Read the explicit declaration from the same hash-bound board, keyed by footprint UUID.
        with open(args.board, encoding="utf-8") as fh:
            source, _ = parse_sexpr(fh.read())
        net_tie_groups = {
            _children(fp, "uuid")[0][1].lower(): [group for form in _children(fp, "net_tie_pad_groups")
                                                for group in form[1:]]
            for fp in _children(source, "footprint") if _children(fp, "net_tie_pad_groups")}
        bds = board.GetDesignSettings()
        settings = bds.m_NetSettings
        copper = [(pcbnew.LSET.Name(l), l) for l in board.GetEnabledLayers().CuStack()]
        layer_ids = dict(copper)
        out = {"kicad_version": pcbnew.Version(), "board": {
            "min_clearance": _mm(bds.m_MinClearance), "hole_clearance": _mm(bds.m_HoleClearance),
            "hole_to_hole": _mm(bds.m_HoleToHoleMin), "edge_clearance": _mm(bds.m_CopperEdgeClearance),
            "min_track_width": _mm(bds.m_TrackMinWidth), "min_via_diameter": _mm(bds.m_ViasMinSize),
            "min_through_drill": _mm(bds.m_MinThroughDrill), "min_annular_width": _mm(bds.m_ViasMinAnnularWidth),
            "min_connection_width": _mm(bds.m_MinConn)},
            "netclasses": {}, "netclass_names": sorted({"Default", *map(str, settings.GetNetclasses().keys())}),
            "items": {}, "new": {}}
        for name in board.GetNetsByName().keys():
            name = str(name)
            out["netclasses"][name] = _netclass(settings, name)
        for fp in board.GetFootprints():
            ref = fp.GetReference()
            footprint_uuid = _item_key(fp).lower()
            net_ties = net_tie_groups.get(footprint_uuid, [])
            for pad in fp.Pads():
                out["items"][_item_key(pad)] = _item(pad, copper, ref, net_ties, footprint_uuid)
            for zone in fp.Zones():
                out["items"][_item_key(zone)] = _item(zone, copper, ref, net_ties, footprint_uuid)
            for shape in list(fp.GraphicalItems()) + list(fp.GetFields()):
                if shape.IsOnCopperLayer() and shape.GetClass() in ("PCB_SHAPE", "PCB_TEXT", "PCB_FIELD"):
                    out["items"][_item_key(shape)] = _item(shape, copper, ref, net_ties, footprint_uuid)
        for item in list(board.GetTracks()) + list(board.Zones()):
            out["items"][_item_key(item)] = _item(item, copper, None)
        for shape in board.GetDrawings():
            if shape.IsOnCopperLayer() and shape.GetClass() in ("PCB_SHAPE", "PCB_TEXT"):
                out["items"][_item_key(shape)] = _item(shape, copper, None)
        tolerance = int(round(request["tolerance"] * 1e6))
        stroke, margins = 0, []
        graphics = [(s, None) for s in board.GetDrawings()]
        graphics += [(s, fp.GetReference()) for fp in board.GetFootprints() for s in fp.GraphicalItems()]
        for shape, ref in graphics:
            if shape.GetClass() != "PCB_SHAPE":
                continue
            if shape.IsOnLayer(pcbnew.Edge_Cuts):
                stroke = max(stroke, shape.GetWidth())
            if shape.IsOnLayer(pcbnew.Margin):
                poly = pcbnew.SHAPE_POLY_SET()
                shape.TransformShapeToPolygon(poly, pcbnew.Margin, 0, tolerance, pcbnew.ERROR_INSIDE)
                margins.append({"id": _item_key(shape), "footprint": ref, "polygons": polygons(poly)})
        out["edges"] = {"stroke_max": _mm(stroke), "margins": margins}
        for net_name in request["nets"]:
            net = board.FindNet(net_name)
            if net is None:
                raise ValueError(f"unknown net {net_name!r}")
            own = {"track": {}, "via": {}}
            for layer_name in request["layers"]:
                track = pcbnew.PCB_TRACK(board)
                track.SetLayer(layer_ids[layer_name])
                track.SetNet(net)
                track.SetWidth(bds.m_TrackMinWidth or 1)
                own["track"][layer_name] = _mm(track.GetOwnClearance(layer_ids[layer_name]))
            via = pcbnew.PCB_VIA(board)
            via.SetViaType(pcbnew.VIATYPE_THROUGH)
            via.SetLayerPair(copper[0][1], copper[-1][1])
            via.SetNet(net)
            for layer_name, layer in copper:
                own["via"][layer_name] = _mm(via.GetOwnClearance(layer))
            own["netclass"] = str(net.GetNetClassName())
            out["new"][net_name] = own
        _write_json_new(args.out, out, indent=1)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"pcb-rule-ops: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    emit({"items": len(out["items"]), "nets": len(out["new"])})
    return 0


if __name__ == "__main__":
    sys.exit(main())
