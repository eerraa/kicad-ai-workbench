"""Board operations that must use KiCad's own pcbnew API.

Run with KiCad 10's bundled interpreter (it ships the pcbnew module):
    <KiCad bin>\\python.exe kicad_ops.py <command> ...   (kai passes its KICAD_PY)

Commands
  facts       Dump footprints, pads, tracks, vias and zones as JSON (KiCad's
              own geometry: absolute pad positions, pad shapes, sizes and
              drills, clearance overrides, zone clearances, the net class
              clearance of every pad and zone, the board minimum clearance and
              hole clearance, track lengths, locks, KIIDs, arc midpoints, zone
              fill hashes,
              the copper area of every track, arc, via and zone fill outside
              the board outline, and the attributes and artwork of every
              footprint: paste and mask apertures, drawings and own zones),
              versioned by FACTS_SCHEMA.
  set-clearances
              Set the clearance override of pads and footprints and the
              clearance of zones by KIID from a JSON spec, keeping the stored
              zone fills (no refill); unknown KIIDs fail.
  prepare     Copy a board, rip up the listed nets, lock every other track and
              via (recording the original lock flags), and export Specctra DSN.
  import-ses  Load a prepared board, import a Specctra session, put every
              footprint back where the prepared board had it, restore the
              original lock flags and save the result.
  place       Set footprint position/rotation/side from a JSON spec
              {ref: [x_mm, y_mm, rotation_deg, "F"|"B"]}; unknown refs fail.

Every command writes only to explicitly named output paths.
"""
import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
from itertools import zip_longest

import pcbnew

import os as _kai_os, sys as _kai_sys
_KAI_PKG_PARENT = _kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.abspath(__file__))))
if _KAI_PKG_PARENT not in _kai_sys.path:
    _kai_sys.path.insert(0, _KAI_PKG_PARENT)
from kai.dsn import hole_clearance
from kai.kicad_backend import swig_runtime

swig_runtime.configure_headless()
emit = swig_runtime.emit


# KiCad turns the board outline and round copper into polygons within the board's max_error
# (5 um by default). Copper reaching less than max_error + this beyond Edge.Cuts is that
# approximation, not copper off the board.
OUTSIDE_TOLERANCE_NM = 1000
# Version of the facts layout, written into every facts file; kailib.board.FACTS_SCHEMA must match it.
# Bumped whenever fields are added or change meaning, so stored or cached facts of an older kicad_ops
# are made again from the board. 1 (unversioned): early files lack arc mids; 2: pad type, shape, size,
# drill, angle, geometry and clearance overrides of pads and footprints; 3: zone clearances, the net class
# clearance of every pad and zone and the board minimum clearance and hole clearance; 4: footprint-owned zones,
# rule area outlines, the identity of the board outline, lands cut by the board edge or foreign holes, pad layers
# limited to the board's own, and the KiCad version; 5: the artwork of footprints; 6: the attributes of footprints,
# and all of their own zones in the artwork.
FACTS_SCHEMA = 6
PAD_TYPES = {int(pcbnew.PAD_ATTRIB_PTH): "thru_hole", int(pcbnew.PAD_ATTRIB_SMD): "smd",
             int(pcbnew.PAD_ATTRIB_CONN): "connect", int(pcbnew.PAD_ATTRIB_NPTH): "np_thru_hole"}
PAD_SHAPES = {int(pcbnew.PAD_SHAPE_CIRCLE): "circle", int(pcbnew.PAD_SHAPE_RECTANGLE): "rect",
              int(pcbnew.PAD_SHAPE_OVAL): "oval", int(pcbnew.PAD_SHAPE_TRAPEZOID): "trapezoid",
              int(pcbnew.PAD_SHAPE_ROUNDRECT): "roundrect", int(pcbnew.PAD_SHAPE_CHAMFERED_RECT): "chamfered_rect",
              int(pcbnew.PAD_SHAPE_CUSTOM): "custom"}
DRILL_SHAPES = {int(pcbnew.PAD_DRILL_SHAPE_CIRCLE): "circle", int(pcbnew.PAD_DRILL_SHAPE_OBLONG): "oval"}


def _mm(v):
    return round(pcbnew.ToMM(v), 6)


def _xy(p):
    return [_mm(p.x), _mm(p.y)]


def _item_key(item):
    """Stable identity for a track/via across save/load: its KIID."""
    return item.m_Uuid.AsString()


def _outside_reference(board, outline, has_outline):
    """The board outline (cutouts are holes) grown by the tolerance, or None without a valid outline."""
    if not has_outline:
        return None
    ref = pcbnew.SHAPE_POLY_SET(outline)
    max_error = board.GetDesignSettings().m_MaxError
    ref.Inflate(max_error + OUTSIDE_TOLERANCE_NM, pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, max_error)
    return ref


def _outside_mm2(poly, ref):
    """Area (mm^2) of `poly` outside the board (`ref` from _outside_reference); None: no outline to check."""
    if ref is None:
        return None
    poly.BooleanSubtract(ref)
    return round(poly.Area() / 1e12, 6)


def _item_outside_mm2(board, item, layers, ref, pads_on):
    """Copper of a track, arc or via (width/diameter included) outside the board, in mm^2: the largest of its
    copper `layers`, each measured on its own (a via's ring on every layer it spans).

    Where it lies on a pad of its own net on that layer the copper is the pad's (a footprint placed on the edge,
    e.g. a track ending at the centre of a pad half off the board), so it does not count: placement is not
    routing. A via inside an F.Cu edge pad still counts with its B.Cu ring."""
    if ref is None:
        return None
    max_error = board.GetDesignSettings().m_MaxError
    worst = 0.0
    for layer in layers:
        poly = pcbnew.SHAPE_POLY_SET()
        item.TransformShapeToPolygon(poly, layer, 0, max_error, pcbnew.ERROR_INSIDE)
        poly.BooleanSubtract(ref)
        if poly.OutlineCount():
            box = poly.BBox()
            for pad in pads_on.get(layer, ()):
                if pad.GetNetCode() == item.GetNetCode() and pad.GetBoundingBox().Intersects(box):
                    cover = pcbnew.SHAPE_POLY_SET()
                    pad.TransformShapeToPolygon(cover, layer, 0, max_error, pcbnew.ERROR_OUTSIDE)
                    poly.BooleanSubtract(cover)
        worst = max(worst, poly.Area() / 1e12)
    return round(worst, 6)


def _poly_sha1(poly):
    """Identity of a filled zone polygon set (every outline and hole vertex, in KiCad's order)."""
    h = hashlib.sha1()
    for i in range(poly.OutlineCount()):
        for ring in [poly.Outline(i)] + [poly.Hole(i, k) for k in range(poly.HoleCount(i))]:
            h.update(b"|")
            for j in range(ring.PointCount()):
                p = ring.CPoint(j)
                h.update(b"%d,%d;" % (p.x, p.y))
    return h.hexdigest()[:16]


def _own_frame(fp):
    """Function from a board position to (x, y) in nm in the footprint's own frame (origin, unrotated, seen from its
    front), which stays the same when the footprint is moved, turned or flipped."""
    turn, origin, side = math.radians(fp.GetOrientationDegrees()), fp.GetPosition(), -1 if fp.IsFlipped() else 1
    cos, sin, ox, oy = math.cos(turn), math.sin(turn), origin.x, origin.y

    def local(p):
        dx, dy = p.x - ox, p.y - oy
        return dx * cos - dy * sin, side * (dy * cos + dx * sin)
    return local


def _rings(poly, owner=None):
    """[[outer ring, hole, ...], ...] in mm. With `owner`, in that footprint's own frame (_own_frame)."""
    local = None if owner is None else _own_frame(owner)

    def point(p):
        return _xy(p) if local is None else [round(v / 1e6, 6) for v in local(p)]
    return [[[point(ring.CPoint(j)) for j in range(ring.PointCount())]
             for ring in [poly.Outline(i)] + [poly.Hole(i, k) for k in range(poly.HoleCount(i))]]
            for i in range(poly.OutlineCount())]


def _outline_sha1(outline):
    """Identity of the board outline, whatever order and start point KiCad chained its Edge.Cuts items in."""
    rings = []
    for polygon in _rings(outline):
        turned = []
        for ring in polygon:
            i = ring.index(min(ring))
            ring = ring[i:] + ring[:i]
            turned.append(min(ring, ring[:1] + ring[:0:-1]))
        rings.append([turned[0], *sorted(turned[1:])])
    return hashlib.sha1(json.dumps(sorted(rings)).encode()).hexdigest()[:16]


# A land counts as cut when the board edge or a foreign hole takes more than this (mm^2) of it.
LAND_EPS_MM2 = 1e-4
_HOLE_CELL_NM = 5000000


def _cut_lands(board, outline, ref, has_outline):
    """{(footprint KIID, pad KIID): [record per copper layer]} of the pads whose copper the board edge, a cutout or another item's hole
    reaches. A record gives the nominal copper (without the pad's own hole), what the edge, foreign non-plated holes
    and foreign plated holes take, what is left (plated holes are not subtracted: a via in a pad keeps the
    connection), the pieces it is left in with the other copper of its net on them, and the lost region."""
    error = board.GetDesignSettings().m_MaxError
    holes, cells, same_net = [], {}, {}
    # A foreign hole must reach further than the polygon error of the hole and the land to count.
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if pad.HasHole():
                poly = pcbnew.SHAPE_POLY_SET()
                pad.TransformHoleToPolygon(poly, 0, error, pcbnew.ERROR_INSIDE)
                holes.append((poly, None, (_item_key(fp), _item_key(pad)), {
                    "id": _item_key(pad), "ref": fp.GetReference(), "pos": _xy(pad.GetPosition()),
                    "size": _xy(pad.GetDrillSize()), "plated": pad.GetAttribute() != pcbnew.PAD_ATTRIB_NPTH}))
    for item in board.GetTracks():
        if item.GetClass() == "PCB_VIA":
            d = swig_runtime.via_drill(item)
            poly = pcbnew.SHAPE_POLY_SET()
            poly.NewOutline()
            for k in range(48):
                a = 2 * math.pi * k / 48
                poly.Append(int(item.GetPosition().x + d / 2 * math.cos(a)),
                            int(item.GetPosition().y + d / 2 * math.sin(a)))
            holes.append((poly, set(item.GetLayerSet().CuStack()), None, {
                "id": _item_key(item), "ref": "via", "pos": _xy(item.GetPosition()), "size": [_mm(d), _mm(d)],
                "plated": True}))
        if item.GetNetCode() > 0:
            for l in ([item.GetLayer()] if item.GetClass() != "PCB_VIA" else item.GetLayerSet().CuStack()):
                same_net.setdefault((item.GetNetCode(), l), []).append(item)

    def cells_of(box):
        return [(cx, cy) for cx in range(box.GetLeft() // _HOLE_CELL_NM, box.GetRight() // _HOLE_CELL_NM + 1)
                for cy in range(box.GetTop() // _HOLE_CELL_NM, box.GetBottom() // _HOLE_CELL_NM + 1)]
    boxes = []
    for i, (poly, *_) in enumerate(holes):
        boxes.append(poly.BBox())
        for cell in cells_of(boxes[i]):
            cells.setdefault(cell, []).append(i)

    def area(poly):
        return round(poly.Area() / 1e12, 6)

    def minus(poly, other):
        left = pcbnew.SHAPE_POLY_SET(poly)
        left.BooleanSubtract(other)
        return left

    def contacts(piece, pad, layer):
        """Other copper of the pad's net on a remaining piece of its land."""
        found, box = [], piece.BBox()
        net = pad.GetNetCode()
        shapes = [(_item_key(t), "via" if t.GetClass() == "PCB_VIA" else "track", t)
                  for t in same_net.get((net, layer), ()) if t.GetBoundingBox().Intersects(box)] if net > 0 else []
        for uid, kind, item in shapes:
            poly = pcbnew.SHAPE_POLY_SET()
            item.TransformShapeToPolygon(poly, layer, 0, error, pcbnew.ERROR_INSIDE)
            poly.BooleanIntersection(piece)
            if poly.Area() > 0:
                found.append({"id": uid, "kind": kind, "mm2": area(poly)})
        for zone in board.Zones() if net > 0 else ():
            if not zone.GetIsRuleArea() and zone.GetNetCode() == net and zone.HasFilledPolysForLayer(layer):
                poly = pcbnew.SHAPE_POLY_SET(zone.GetFilledPolysList(layer))
                poly.BooleanIntersection(piece)
                if poly.Area() > 0:
                    found.append({"id": _item_key(zone), "kind": "zone", "mm2": area(poly)})
        return found

    out = {}
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            uid, own = (_item_key(fp), _item_key(pad)), pcbnew.SHAPE_POLY_SET()
            if pad.HasHole():
                pad.TransformHoleToPolygon(own, 0, error, pcbnew.ERROR_INSIDE)
            for layer in pad.GetLayerSet().CuStack():
                if not board.IsLayerEnabled(layer) or not pad.FlashLayer(layer):
                    continue
                land = pcbnew.SHAPE_POLY_SET()
                pad.TransformShapeToPolygon(land, layer, 0, error, pcbnew.ERROR_INSIDE)
                land.Simplify()
                if pad.HasHole():
                    land.BooleanSubtract(own)
                nominal = area(land)
                if nominal <= LAND_EPS_MM2:
                    continue
                box = land.BBox()
                near = sorted({i for cell in cells_of(box) for i in cells.get(cell, ())})
                cut, edge_lost = land, 0.0
                if has_outline and area(minus(land, ref)) > LAND_EPS_MM2:
                    cut = pcbnew.SHAPE_POLY_SET(land)
                    cut.BooleanIntersection(outline)
                    edge_lost = round(nominal - area(cut), 6)
                cutters, unplated, plated = [], pcbnew.SHAPE_POLY_SET(), pcbnew.SHAPE_POLY_SET()
                for i in near:
                    poly, layers, owner, rec = holes[i]
                    if owner == uid or not boxes[i].Intersects(box) or (layers and layer not in layers):
                        continue
                    hit = pcbnew.SHAPE_POLY_SET(poly)
                    hit.BooleanIntersection(land)
                    if area(hit) > LAND_EPS_MM2:
                        cutters.append(dict(rec, mm2=area(hit)))
                        (plated if rec["plated"] else unplated).BooleanAdd(poly)
                left = minus(cut, unplated) if unplated.OutlineCount() else cut
                npth_lost = round(area(cut) - area(left), 6)
                plated_lost = round(area(left) - area(minus(left, plated)), 6) if plated.OutlineCount() else 0.0
                if edge_lost <= 0 and npth_lost <= 0 and plated_lost <= 0:
                    continue
                rec = {"layer": board.GetLayerName(layer), "nominal_mm2": nominal, "edge_lost_mm2": edge_lost,
                       "npth_lost_mm2": npth_lost, "plated_lost_mm2": plated_lost, "retained_mm2": area(left),
                       "cutters": cutters}
                if edge_lost > 0 or npth_lost > 0:
                    pieces = []
                    for i in range(left.OutlineCount()):
                        piece = pcbnew.SHAPE_POLY_SET()
                        piece.AddOutline(left.Outline(i))
                        for k in range(left.HoleCount(i)):
                            piece.AddHole(left.Hole(i, k), 0)
                        pieces.append({"mm2": area(piece), "contacts": contacts(piece, pad, layer)})
                    rec.update(fragments=pieces, lost=_rings(minus(land, left)))
                out.setdefault(uid, []).append(rec)
    return out


def _clearance(item):
    """The item's local clearance in mm: a pad's or footprint's override (None when it has none) or a copper
    zone's clearance."""
    v = item.GetLocalClearance()
    return None if v is None else _mm(v)


def _pad_geometry(pad, layers):
    """Identity of a pad's copper and hole in its own frame (independent of its position and angle): type,
    padstack mode, drill, and on each copper layer the shape, size, offset, corner ratios, chamfers, trapezoid
    delta and, for custom pads, the anchor shape and the merged primitives."""
    h = hashlib.sha1()
    d = pad.GetDrillSize()
    h.update(b"%d|%d|%d %d %d|" % (int(pad.GetAttribute()), int(pad.Padstack().Mode()), int(pad.GetDrillShape()),
                                   d.x, d.y))
    for layer in layers:
        size, off, delta = pad.GetSize(layer), pad.GetOffset(layer), pad.GetDelta(layer)
        shape = int(pad.GetShape(layer))
        h.update(b"%d %d %d %d %d %d %d %r %r %d|" % (
            shape, size.x, size.y, off.x, off.y, delta.x, delta.y, pad.GetRoundRectRadiusRatio(layer),
            pad.GetChamferRectRatio(layer), int(pad.GetChamferPositions(layer))))
        if shape == int(pcbnew.PAD_SHAPE_CUSTOM):
            merged = pcbnew.SHAPE_POLY_SET()
            pad.MergePrimitivesAsPolygon(layer, merged)
            h.update(b"%d %s|" % (int(pad.GetAnchorPadShape(layer)), _poly_sha1(merged).encode()))
    return h.hexdigest()[:16]


def _pad_shape(pad, layers):
    """Type, shape and size (on its first copper layer), drill, angle in the footprint, geometry identity and
    clearance override of a pad."""
    first = layers[0] if layers else pcbnew.F_Cu
    size, drill = pad.GetSize(first), pad.GetDrillSize()
    has_drill = drill.x > 0 or drill.y > 0
    return {"type": PAD_TYPES.get(int(pad.GetAttribute()), str(int(pad.GetAttribute()))),
            "shape": PAD_SHAPES.get(int(pad.GetShape(first)), str(int(pad.GetShape(first)))),
            "size": _xy(size),
            "drill": _xy(drill) if has_drill else None,
            "drill_shape": DRILL_SHAPES.get(int(pad.GetDrillShape())) if has_drill else None,
            "angle": round(pad.GetFPRelativeOrientation().AsDegrees() % 360.0, 4),
            "geometry": _pad_geometry(pad, layers),
            "clearance": _clearance(pad)}


def _attributes(fp):
    """The words of (attr ...) in the board file, and "net_tie 1,2" for each group of pads the footprint may short."""
    flags = fp.GetAttributes()
    words = {"smd": flags & pcbnew.FP_SMD, "through_hole": flags & pcbnew.FP_THROUGH_HOLE,
             "board_only": fp.IsBoardOnly(), "exclude_from_pos_files": fp.IsExcludedFromPosFiles(),
             "exclude_from_bom": fp.IsExcludedFromBOM(), "dnp": fp.IsDNP(),
             "allow_soldermask_bridges": fp.AllowSolderMaskBridges(),
             "allow_missing_courtyard": fp.AllowMissingCourtyard()}
    ties = [sorted({p.GetNumber() for p in fp.GetNetTiePads(pad)}) for pad in fp.Pads()] if fp.IsNetTie() else []
    return [word for word, on in words.items() if on] + sorted({"net_tie " + ",".join(tie) for tie in ties if tie})


# Turning a footprint moves its points by less than this in its own frame: KiCad rounds each to the nm.
TURN_ROUNDING_NM = 10


def _aperture(pad, layer, flipped):
    """Shape of a pad on a layer beside which it has no copper, seen from the front of its footprint: KiCad mirrors
    the offset, trapezoid, chamfers and custom shape of a flipped pad top to bottom."""
    side = -1 if flipped else 1
    size, off, delta, shape = pad.GetSize(layer), pad.GetOffset(layer), pad.GetDelta(layer), int(pad.GetShape(layer))
    corners = int(pad.GetChamferPositions(layer))  # bits: top left, top right, bottom left, bottom right
    form = [shape, size.x, size.y, off.x, side * off.y, delta.x, side * delta.y, pad.GetRoundRectRadiusRatio(layer),
            pad.GetChamferRectRatio(layer), (corners & 3) << 2 | corners >> 2 if flipped else corners]
    if shape == int(pcbnew.PAD_SHAPE_CUSTOM):
        merged = pcbnew.SHAPE_POLY_SET()
        pad.MergePrimitivesAsPolygon(layer, merged)
        points = [merged.CVertex(i) for i in range(merged.TotalVertices())]
        form += [int(pad.GetAnchorPadShape(layer)), sorted((p.x, side * p.y) for p in points)]
    return form


def _text_form(text, flipped, local):
    """(settings, [its position, a point 1 mm ahead in its reading direction]) of a text."""
    pos, size, turn = text.GetTextPos(), text.GetTextSize(), math.radians(text.GetTextAngleDegrees())
    step, justify = -1e6 if text.IsMirrored() else 1e6, (int(text.GetHorizJustify()), int(text.GetVertJustify()))
    dx, dy = round(step * math.cos(turn)), round(-step * math.sin(turn))
    if text.IsKeepUpright():  # KiCad reads it the other way round once its footprint is turned: count both as one
        (x0, y0), (x1, y1) = local(pos), local(pcbnew.VECTOR2I(pos.x + dx, pos.y + dy))
        if y1 - y0 < -TURN_ROUNDING_NM or (y1 - y0 <= TURN_ROUNDING_NM and x1 < x0):
            dx, dy, justify = -dx, -dy, (-justify[0], -justify[1])
    return ([text.GetShownText(True), size.x, size.y, text.GetTextThickness(), text.IsBold(), text.IsItalic(),
             text.GetFontName(), text.GetLineSpacing(), text.IsMirrored() != flipped, text.IsKnockout(), justify],
            [pos, pcbnew.VECTOR2I(pos.x + dx, pos.y + dy)])


def _poly_lines(poly):
    return [[ring.CPoint(j) for j in range(ring.PointCount())] for i in range(poly.OutlineCount())
            for ring in [poly.Outline(i)] + [poly.Hole(i, k) for k in range(poly.HoleCount(i))]]


def _drawing(item, flipped, local):
    """(settings, lines of board positions, whether they are closed) of a graphic or text of a footprint."""
    if isinstance(item, pcbnew.PCB_DIMENSION_BASE):  # KiCad places its text and arrows anew when it is turned
        return [item.GetClass(), item.GetShownText(True)], [[item.GetStart(), item.GetEnd()]], False
    if isinstance(item, pcbnew.PCB_TEXT):
        settings, line = _text_form(item, flipped, local)
        return settings, [line], False
    if not isinstance(item, pcbnew.PCB_SHAPE):  # a barcode; a table or picture by its place alone
        return [item.GetClass(), *(getattr(item, name)() for name in ("GetText", "GetWidth", "GetHeight")
                                   if hasattr(item, name))], [[item.GetPosition()]], False
    shape, start, end = item.GetShape(), item.GetStart(), item.GetEnd()
    settings = [int(shape), item.GetWidth(), int(item.GetFillMode()), item.HasSolderMask(),
                item.GetLocalSolderMaskMargin()]
    if isinstance(item, pcbnew.PCB_TEXTBOX):
        settings += [item.GetShownText(True), item.GetTextWidth(), item.GetTextHeight()]
    if shape == pcbnew.SHAPE_T_POLY:
        return ["polygon", 0, *settings[1:]], _poly_lines(item.GetPolyShape()), True
    if shape == pcbnew.SHAPE_T_RECTANGLE:  # its corners, because turning it by, say, 30 degrees makes it a polygon
        return ["polygon", item.GetCornerRadius(), *settings[1:]], [
            [start, pcbnew.VECTOR2I(end.x, start.y), end, pcbnew.VECTOR2I(start.x, end.y)]], True
    if shape == pcbnew.SHAPE_T_ARC:  # flipping an arc exchanges its ends
        return settings, [[end, item.GetArcMid(), start] if flipped else [start, item.GetArcMid(), end]], False
    if shape == pcbnew.SHAPE_T_BEZIER:
        return settings, [[start, item.GetBezierC1(), item.GetBezierC2(), end]], False
    return settings, [[start, end]], False  # a segment, or centre and a point of a circle


def _zone_settings(zone):
    """The net and settings of a footprint's own zone or rule area; KiCad compares the settings with the library."""
    return [zone.GetNetname(), zone.GetZoneName(), zone.GetAssignedPriority(), zone.GetIsRuleArea(),
            zone.GetDoNotAllowTracks(), zone.GetDoNotAllowVias(), zone.GetDoNotAllowPads(),
            zone.GetDoNotAllowZoneFills(), zone.GetDoNotAllowFootprints(), zone.GetLocalClearance(),
            zone.GetMinThickness(), zone.GetPadConnection(), zone.GetThermalReliefGap(),
            zone.GetThermalReliefSpokeWidth(), zone.GetCornerSmoothingType(), zone.GetCornerRadius(),
            zone.GetIslandRemovalMode(), zone.GetMinIslandArea(), zone.GetFillMode(), zone.GetHatchThickness(),
            zone.GetHatchGap(), zone.GetHatchOrientation().AsDegrees(), zone.GetHatchSmoothingLevel(),
            zone.GetHatchSmoothingValue(), zone.GetHatchHoleMinArea(), zone.GetHatchBorderAlgorithm()]


def _artwork(board):
    """What each footprint has beside the copper of its pads: {"id", "items": ["KIID what settings line|ring x,y ..."]}.

    One item per pad with mask, paste or other non-copper layers (what: "pad"), per graphic or visible text (what: its
    layer) and per zone or rule area (what: "zone"). `settings` is a hash of what shapes it, such as the margins that
    apply to a pad and its own shape where it has no copper, a line width or the shown text. The points are nm in
    the footprint's own frame, not part of the hash, because turning a footprint rounds them (kai.artwork compares
    them). KiCad does not hand out the dash style of lines."""
    names, layers_of, out = {}, {}, []

    def name(layer, flipped):
        if (layer, flipped) not in names:
            names[layer, flipped] = pcbnew.LSET.Name(board.FlipLayer(layer) if flipped else layer)
        return names[layer, flipped]

    def pad_layers(pad):
        """[(layer beside the copper, whether the pad has no copper on that side)]"""
        layers = pad.GetLayerSet()
        key = layers.FmtHex()
        if key not in layers_of:
            layers_of[key] = [
                (l, not layers.Contains(pcbnew.B_Cu if pcbnew.IsBackLayer(l) else pcbnew.F_Cu))
                for l in layers.Seq() if not pcbnew.IsCopperLayer(l)]
        return layers_of[key]

    def margin(pad, layer):
        if layer in (pcbnew.F_Mask, pcbnew.B_Mask):
            return pad.GetSolderMaskExpansion(layer)
        if layer in (pcbnew.F_Paste, pcbnew.B_Paste):
            m = pad.GetSolderPasteMargin(layer)
            return m.x, m.y
        return None

    for fp in board.GetFootprints():
        local, flipped, items = _own_frame(fp), fp.IsFlipped(), []

        def add(item, what, settings, lines, closed=False):
            points = " / ".join(" ".join("%d,%d" % (round(x), round(y)) for x, y in map(local, line)) for line in lines)
            items.append(f"{_item_key(item)} {what} {hashlib.sha1(repr(settings).encode()).hexdigest()[:8]} "
                         f"{'ring' if closed else 'line'} {points}")
        for pad in fp.Pads():
            if layers := pad_layers(pad):
                add(pad, "pad", sorted([name(l, flipped), margin(pad, l), _aperture(pad, l, flipped) if own else None]
                                       for l, own in layers), [[pad.GetPosition()]])
        for item in [*fp.GraphicalItems(), *(f for f in fp.GetFields() if f.IsVisible())]:
            add(item, name(item.GetLayer(), flipped), *_drawing(item, flipped, local))
        for zone in fp.Zones():
            layers = sorted(name(layer, flipped) for layer in zone.GetLayerSet().Seq()  # a save drops the others
                            if not pcbnew.IsCopperLayer(layer) or board.IsLayerEnabled(layer))
            add(zone, "zone", [layers, *_zone_settings(zone)], _poly_lines(zone.Outline()), True)
        out.append({"id": _item_key(fp), "items": items})
    return out


def collect_facts(board, board_path):
    """Collect the legacy facts layout without loading, saving or modifying the board."""
    out = {"schema": FACTS_SCHEMA, "board": board_path, "kicad_version": pcbnew.Version(), "footprints": [],
           "tracks": [], "vias": [], "zones": []}
    copper = [board.GetLayerName(l) for l in board.GetEnabledLayers().CuStack()]
    out["copper_layers"] = copper
    out["copper_ids"] = [pcbnew.LSET.Name(l) for l in board.GetEnabledLayers().CuStack()]  # no user names
    out["nets"] = sorted(
        {n.GetNetname() for n in board.GetNetInfo().NetsByNetcode().values() if n.GetNetCode() > 0}
    )
    outline = pcbnew.SHAPE_POLY_SET()
    has_outline = bool(board.GetBoardPolygonOutlines(outline, False)) and outline.OutlineCount() > 0
    out["has_board_outline"] = has_outline
    ref = _outside_reference(board, outline, has_outline)
    settings = board.GetDesignSettings()
    out["min_clearance"] = _mm(settings.m_MinClearance)
    out["min_hole_clearance"] = _mm(settings.m_HoleClearance)
    classes = {}  # net name -> clearance (mm) of its effective net class, as the project assigns it

    def netclass_clearance(net):
        if net not in classes:
            classes[net] = _mm(settings.m_NetSettings.GetEffectiveNetClass(net).GetClearance())
        return classes[net]
    pads_on = {}  # copper layer -> pads on it
    for fp in board.GetFootprints():
        pads = []
        for pad in fp.Pads():
            cu = [l for l in pad.GetLayerSet().CuStack() if board.IsLayerEnabled(l)]
            for l in cu:
                pads_on.setdefault(l, []).append(pad)
            pads.append(
                {
                    "id": _item_key(pad),
                    "number": pad.GetNumber(),
                    "net": pad.GetNetname(),
                    "pos": _xy(pad.GetPosition()),
                    "layers": [board.GetLayerName(l) for l in cu],
                    "pinfunction": pad.GetPinFunction(),
                    "pintype": pad.GetPinType(),
                    "inside_outline": bool(outline.Contains(pad.GetPosition())) if has_outline else None,
                    **_pad_shape(pad, cu),
                    "netclass_clearance": netclass_clearance(pad.GetNetname()),
                }
            )
        out["footprints"].append(
            {
                "id": _item_key(fp),
                "ref": fp.GetReference(),
                "value": fp.GetValue(),
                "fpid": fp.GetFPIDAsString(),
                "pos": _xy(fp.GetPosition()),
                "rot": round(fp.GetOrientationDegrees(), 4),
                "layer": board.GetLayerName(fp.GetLayer()),
                "locked": fp.IsLocked(),
                "dnp": bool(fp.IsDNP()) if hasattr(fp, "IsDNP") else False,
                "attributes": _attributes(fp),
                "clearance": _clearance(fp),
                "pads": pads,
                "zones": [],  # its own rule areas and copper zones, filled below
            }
        )
    for t in board.GetTracks():
        cls = t.GetClass()
        if cls == "PCB_VIA":
            via = pcbnew.Cast_to_PCB_VIA(t) if hasattr(pcbnew, "Cast_to_PCB_VIA") else t
            layers = list(via.GetLayerSet().CuStack())  # padstacks may size the via per layer
            vw = swig_runtime.via_width(via, pcbnew_mod=pcbnew)
            vd = swig_runtime.via_drill(via)
            out["vias"].append(
                {
                    "id": _item_key(t),
                    "net": t.GetNetname(),
                    "pos": _xy(t.GetPosition()),
                    "width": _mm(vw) if vw is not None else None,
                    "drill": _mm(vd) if vd is not None else None,
                    "layers": [board.GetLayerName(l) for l in layers],
                    "locked": t.IsLocked(),
                    "outside_mm2": _item_outside_mm2(board, via, layers, ref, pads_on),
                }
            )
        else:
            rec = {
                "id": _item_key(t),
                "kind": "arc" if cls == "PCB_ARC" else "segment",
                "net": t.GetNetname(),
                "layer": board.GetLayerName(t.GetLayer()),
                "width": _mm(t.GetWidth()),
                "start": _xy(t.GetStart()),
                "end": _xy(t.GetEnd()),
                "length": _mm(t.GetLength()),
                "locked": t.IsLocked(),
                "outside_mm2": _item_outside_mm2(board, t, [t.GetLayer()], ref, pads_on),
            }
            if cls == "PCB_ARC":
                rec["mid"] = _xy(t.GetMid())
            out["tracks"].append(rec)
    def zone_record(z):
        poly = z.Outline()
        corners = [_xy(poly.CVertex(i)) for i in range(poly.TotalVertices())]
        fills = {}
        if not z.GetIsRuleArea():
            for l in z.GetLayerSet().CuStack():
                if z.HasFilledPolysForLayer(l):
                    fill = z.GetFilledPolysList(l)
                    fills[board.GetLayerName(l)] = {
                        "sha1": _poly_sha1(fill), "area_mm2": round(fill.Area() / 1e12, 6),
                        "outside_mm2": _outside_mm2(pcbnew.SHAPE_POLY_SET(fill), ref)}
        rec = {
            "id": _item_key(z),
            "net": z.GetNetname(),
            "layers": [board.GetLayerName(l) for l in z.GetLayerSet().CuStack() if board.IsLayerEnabled(l)],
            "priority": z.GetAssignedPriority() if hasattr(z, "GetAssignedPriority") else None,
            "keepout": bool(z.GetIsRuleArea()),
            "name": z.GetZoneName(),
            # clearance setting of a copper zone and the clearance of its net's net class
            "clearance": None if z.GetIsRuleArea() else _clearance(z),
            "netclass_clearance": None if z.GetIsRuleArea() else netclass_clearance(z.GetNetname()),
            # outline identity (detects reshaped zones/keepouts) and keepout rules
            "outline_sha1": hashlib.sha1(json.dumps(corners).encode()).hexdigest()[:16],
            "rules": {
                "no_tracks": z.GetDoNotAllowTracks(),
                "no_vias": z.GetDoNotAllowVias(),
                "no_pads": z.GetDoNotAllowPads(),
                "no_zone_fills": z.GetDoNotAllowZoneFills(),
                "no_footprints": z.GetDoNotAllowFootprints(),
            } if z.GetIsRuleArea() else None,
            # stored fill per copper layer (what plots and Gerbers use until the next refill)
            "fill": fills,
        }
        if z.GetIsRuleArea():
            rec["outline"] = _rings(poly)
        return rec

    out["zones"] = [zone_record(z) for z in board.Zones()]
    for fp, rec in zip(board.GetFootprints(), out["footprints"]):
        for z in fp.Zones():
            rec["zones"].append(dict(zone_record(z), outline_local=_rings(z.Outline(), fp)))
    out["outline_sha1"] = _outline_sha1(outline) if has_outline else None
    out["land_tolerance"] = _mm(settings.m_MaxError)
    lands = _cut_lands(board, outline, ref, has_outline)
    for rec in out["footprints"]:
        for pad in rec["pads"]:
            if (rec["id"], pad["id"]) in lands:
                pad["land"] = lands[rec["id"], pad["id"]]
    # Apart from the footprints, whose records are compared as a whole: artwork must not make one another part.
    out["artwork"] = _artwork(board)
    return out


def cmd_facts(args):
    board = swig_runtime.load_board(pcbnew, args.board)
    _write_json_new(args.out, collect_facts(board, args.board), indent=1)
    return 0


_SYNC_SKIP_FIELDS = frozenset(("Reference", "Value", "Footprint"))


def _footprint_pad_bbox_center(fp, enabled_copper: set[int] | None = None) -> tuple[list[float] | None, float]:
    """Return `(pad_bbox_center_mm, origin_offset_mm)` in KiCad board coords, invariant to footprint rotation.

    Uses KiCad's zero-clearance `TransformShapeToPolygon` across enabled, flashed copper layers for every
    copper pad (covering custom pad primitives + anchor, pad offsets, multi-layer padstacks, and curved
    shapes while excluding NPTH drill-only and technical-only pads), inverse-rotates every vertex into the
    footprint's unrotated local frame without mutating or cloning the footprint, then rotates the envelope
    center back into board coordinates so arbitrary angles remain exact.
    """
    pads = list(fp.Pads())
    if not pads:
        return None, 0.0
    if enabled_copper is None:
        board = fp.GetBoard() if hasattr(fp, "GetBoard") else None
        if board is not None:
            enabled_copper = set(board.GetEnabledLayers().CuStack())
    pos = fp.GetPosition()
    px, py = _mm(pos.x), _mm(pos.y)
    fp_deg = float(fp.GetOrientationDegrees())
    rad = math.radians(fp_deg)
    c, s = math.cos(rad), math.sin(rad)
    max_error = pcbnew.FromMM(0.001)

    min_x = float("inf")
    max_x = float("-inf")
    min_y = float("inf")
    max_y = float("-inf")
    has_vertex = False
    for pad in pads:
        if int(pad.GetAttribute()) == int(pcbnew.PAD_ATTRIB_NPTH):
            continue
        cu = [l for l in pad.GetLayerSet().CuStack() if enabled_copper is None or l in enabled_copper]
        if not cu:
            continue
        for layer in cu:
            if hasattr(pad, "FlashLayer") and not pad.FlashLayer(layer):
                continue
            poly = pcbnew.SHAPE_POLY_SET()
            pad.TransformShapeToPolygon(poly, layer, 0, max_error, pcbnew.ERROR_INSIDE)
            for i in range(poly.OutlineCount()):
                ring = poly.Outline(i)
                for j in range(ring.PointCount()):
                    pt = ring.CPoint(j)
                    vx, vy = _mm(pt.x) - px, _mm(pt.y) - py
                    # Inverse KiCad rotation (-fp_deg in Gerber Y-up = +fp_deg in KiCad Y-down) into unrotated frame.
                    ux = vx * c - vy * s
                    uy = vx * s + vy * c
                    if ux < min_x:
                        min_x = ux
                    if ux > max_x:
                        max_x = ux
                    if uy < min_y:
                        min_y = uy
                    if uy > max_y:
                        max_y = uy
                    has_vertex = True

    if not has_vertex:
        return None, 0.0
    cx_u = 0.5 * (min_x + max_x)
    cy_u = 0.5 * (min_y + max_y)
    # Rotate unrotated bbox center back into KiCad board coordinates.
    cx = px + cx_u * c + cy_u * s
    cy = py - cx_u * s + cy_u * c
    dist = math.hypot(cx_u, cy_u)
    return [round(cx, 4), round(cy, 4)], round(dist, 4)


def collect_sync_meta(board) -> dict:
    """Collect footprint sync metadata (KIID_PATH, fields with UUIDs, flags, pad geometry/clearance)."""
    enabled_copper = set(board.GetEnabledLayers().CuStack())
    footprints = []
    for fp in board.GetFootprints():
        fields = {}
        for f in fp.GetFields():
            name = f.GetName()
            if name in _SYNC_SKIP_FIELDS:
                continue
            fields[name] = {
                "id": _item_key(f),
                "text": f.GetText(),
                "visible": bool(f.IsVisible()),
            }
        pads = []
        for pad in fp.Pads():
            cu = list(pad.GetLayerSet().CuStack())
            pads.append({
                "id": _item_key(pad),
                "number": pad.GetNumber(),
                "net": pad.GetNetname(),
                "pinfunction": pad.GetPinFunction(),
                "pintype": pad.GetPinType(),
                "geometry": _pad_geometry(pad, cu),
                "clearance": _clearance(pad),
            })
        cls_raw = fp.GetComponentClassAsString() if hasattr(fp, "GetComponentClassAsString") else ""
        pad_bbox_center, origin_offset_mm = _footprint_pad_bbox_center(fp, enabled_copper)
        footprints.append({
            "id": _item_key(fp),
            "ref": fp.GetReference(),
            "value": fp.GetValue(),
            "fpid": fp.GetFPIDAsString(),
            "path": fp.GetPath().AsString(),
            "sheetname": fp.GetSheetname() if hasattr(fp, "GetSheetname") else "",
            "sheetfile": fp.GetSheetfile() if hasattr(fp, "GetSheetfile") else "",
            "component_class_str": cls_raw or "",
            "layer": pcbnew.LSET.Name(fp.GetLayer()),
            "pos": _xy(fp.GetPosition()),
            "pad_bbox_center": pad_bbox_center,
            "origin_offset_mm": origin_offset_mm,
            "is_smd": bool(fp.GetAttributes() & pcbnew.FP_SMD),
            "rotation": round(fp.GetOrientationDegrees(), 4),
            "locked": bool(fp.IsLocked()),
            "dnp": bool(fp.IsDNP()) if hasattr(fp, "IsDNP") else False,
            "exclude_from_bom": bool(fp.IsExcludedFromBOM()) if hasattr(fp, "IsExcludedFromBOM") else False,
            "exclude_from_pos_files": bool(fp.IsExcludedFromPosFiles()) if hasattr(fp, "IsExcludedFromPosFiles") else False,
            "board_only": bool(fp.IsBoardOnly()) if hasattr(fp, "IsBoardOnly") else False,
            "is_net_tie": bool(fp.IsNetTie()) if hasattr(fp, "IsNetTie") else False,
            "fields": fields,
            "pads": pads,
        })
    footprints.sort(key=lambda item: item["id"])
    return {
        "schema": "kai.pcb-sync-meta/1",
        "kicad_version": pcbnew.Version(),
        "footprints": footprints,
    }


def cmd_sync_meta(args):
    board = swig_runtime.load_board(pcbnew, args.board)
    _write_json_new(args.out, collect_sync_meta(board), indent=1)
    return 0


_ALIAS_TECH_LAYERS = (pcbnew.F_Mask, pcbnew.B_Mask, pcbnew.F_Paste, pcbnew.B_Paste)
_ALIAS_POS_TOL_NM = 10  # 10 nm (0.00001 mm): absorbs 1 nm trig rounding at arbitrary angles
_ALIAS_AMBIG_NM = 5000  # 0.005 mm: refuse overlapping same-number pads


def _courtyard_equivalent(fp_a, fp_b, tol_mm: float = 0.005) -> bool:
    tol_nm = pcbnew.FromMM(tol_mm)
    err_nm = pcbnew.FromMM(0.001)
    for clayer in (pcbnew.F_CrtYd, pcbnew.B_CrtYd):
        ca = pcbnew.SHAPE_POLY_SET(fp_a.GetCourtyard(clayer))
        cb = pcbnew.SHAPE_POLY_SET(fp_b.GetCourtyard(clayer))
        if ca.OutlineCount() == 0 and cb.OutlineCount() == 0:
            continue
        if (ca.OutlineCount() == 0) != (cb.OutlineCount() == 0):
            return False
        ia = pcbnew.SHAPE_POLY_SET(ca)
        ia.Inflate(tol_nm, pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, err_nm)
        ib = pcbnew.SHAPE_POLY_SET(cb)
        ib.Inflate(tol_nm, pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, err_nm)
        da = pcbnew.SHAPE_POLY_SET(ca)
        da.BooleanSubtract(ib)
        db = pcbnew.SHAPE_POLY_SET(cb)
        db.BooleanSubtract(ia)
        if (da.Area() / 1e12) > 1e-6 or (db.Area() / 1e12) > 1e-6:
            return False
    return True


def _fp_zones_sig(fp) -> list:
    sigs = []
    for z in fp.Zones():
        poly = z.Outline()
        pts = tuple((round(poly.CVertex(i).x / 10), round(poly.CVertex(i).y / 10))
                    for i in range(poly.TotalVertices()))
        sigs.append((
            bool(z.GetIsRuleArea()),
            (z.GetDoNotAllowTracks(), z.GetDoNotAllowVias(), z.GetDoNotAllowPads(), z.GetDoNotAllowZoneFills(),
             z.GetDoNotAllowFootprints()) if z.GetIsRuleArea() else (),
            tuple(sorted(pcbnew.LSET.Name(l) for l in z.GetLayerSet().CuStack())),
            pts,
        ))
    sigs.sort()
    return sigs


def _alias_pad_desc(pad, enabled_copper: set[int]) -> dict:
    pos = pad.GetPosition()
    cu = [l for l in pad.GetLayerSet().CuStack() if l in enabled_copper]
    tech = tuple(sorted(pcbnew.LSET.Name(l) for l in pad.GetLayerSet().Seq() if l in _ALIAS_TECH_LAYERS))
    drill = pad.GetDrillSize()
    return {
        "number": pad.GetNumber(),
        "pos_nm": (int(pos.x), int(pos.y)),
        "attr": int(pad.GetAttribute()),
        "cu": tuple(pcbnew.LSET.Name(l) for l in cu),
        "tech": tech,
        "drill": (int(drill.x), int(drill.y)),
        "drill_shape": int(pad.GetDrillShape()),
        "geometry": _pad_geometry(pad, cu),
        "rel_ang": round(pad.GetFPRelativeOrientation().AsDegrees() % 360.0, 3) % 360.0,
        "mask_margin": pad.GetLocalSolderMaskMargin() if hasattr(pad, "GetLocalSolderMaskMargin") else None,
        "paste_margin": pad.GetLocalSolderPasteMargin() if hasattr(pad, "GetLocalSolderPasteMargin") else None,
        "paste_ratio": pad.GetLocalSolderPasteMarginRatio() if hasattr(pad, "GetLocalSolderPasteMarginRatio") else None,
        "clearance": pad.GetLocalClearance(),
    }


def _has_ambiguous_pads(pads: list[dict]) -> bool:
    for i in range(len(pads)):
        for j in range(i + 1, len(pads)):
            if pads[i]["number"] == pads[j]["number"] and pads[i]["attr"] == pads[j]["attr"]:
                dx = pads[i]["pos_nm"][0] - pads[j]["pos_nm"][0]
                dy = pads[i]["pos_nm"][1] - pads[j]["pos_nm"][1]
                if math.hypot(dx, dy) <= _ALIAS_AMBIG_NM:
                    return True
    return False


def load_template(pretty_dir, fp_name, mod_sha256):
    """(a new footprint, None), or (None, why not). The file is read once, compared with its pinned SHA-256 and loaded
    from a private .pretty, so nothing can change in between and a corrupt sibling cannot break KiCad's cache."""
    mod_path = os.path.join(pretty_dir, fp_name + ".kicad_mod")
    if not os.path.isfile(mod_path):
        return None, "template_not_found"
    with open(mod_path, "rb") as fh:
        raw_bytes = fh.read()
    if hashlib.sha256(raw_bytes).hexdigest() != mod_sha256.lower():
        return None, "template_sha256_mismatch"
    with tempfile.TemporaryDirectory(prefix="kai-fp-", suffix=".pretty", dir=os.environ.get("TMPDIR")) as iso_dir:
        with open(os.path.join(iso_dir, fp_name + ".kicad_mod"), "wb") as fh:
            fh.write(raw_bytes)
        fp = pcbnew.FootprintLoad(iso_dir, fp_name, False)
    return fp, None if fp is not None else "template_load_failed"


def check_footprint_aliases(board, candidates: list[dict]) -> dict:
    """Verify whether target `.kicad_mod` templates are placed-equivalent aliases of existing board footprints."""
    enabled_lset = board.GetEnabledLayers()
    enabled_copper = set(enabled_lset.CuStack())
    board_fps = {_item_key(fp).lower(): fp for fp in board.GetFootprints()}
    attr_mask = int(pcbnew.FP_SMD) | int(pcbnew.FP_THROUGH_HOLE)
    results = []

    for cand in candidates:
        uid = cand["id"].lower()
        old_fp = board_fps.get(uid)
        reasons: list[str] = []
        if old_fp is None:
            results.append({"id": cand["id"], "ref": cand.get("ref", ""), "equivalent": False,
                            "reasons": ["footprint_not_found"]})
            continue
        if old_fp.IsLocked():
            reasons.append("footprint_locked")
        if cand.get("from_fpid") and old_fp.GetFPIDAsString() != cand["from_fpid"]:
            reasons.append("source_fpid_changed")
        new_fp, fault = load_template(cand["pretty_dir"], cand["fp_name"], cand["mod_sha256"])
        if new_fp is None:
            reasons.append(fault)
            results.append({"id": cand["id"], "ref": cand.get("ref", ""), "equivalent": False,
                            "reasons": sorted(set(reasons))})
            continue
        temp_board = pcbnew.BOARD()
        temp_board.SetEnabledLayers(enabled_lset)
        new_fp.SetPosition(old_fp.GetPosition())
        temp_board.Add(new_fp)
        if old_fp.IsFlipped() and not new_fp.IsFlipped():
            new_fp.Flip(new_fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        new_fp.SetOrientationDegrees(old_fp.GetOrientationDegrees())

        if (int(old_fp.GetAttributes()) & attr_mask) != (int(new_fp.GetAttributes()) & attr_mask):
            reasons.append("footprint_attribute_mismatch")
        old_nt = bool(old_fp.IsNetTie()) if hasattr(old_fp, "IsNetTie") else False
        new_nt = bool(new_fp.IsNetTie()) if hasattr(new_fp, "IsNetTie") else False
        if old_nt != new_nt:
            reasons.append("net_tie_mismatch")
        if _fp_zones_sig(old_fp) != _fp_zones_sig(new_fp):
            reasons.append("footprint_zone_mismatch")
        if not _courtyard_equivalent(old_fp, new_fp):
            reasons.append("courtyard_mismatch")

        old_pads = [_alias_pad_desc(p, enabled_copper) for p in old_fp.Pads()]
        new_pads = [_alias_pad_desc(p, enabled_copper) for p in new_fp.Pads()]
        if len(old_pads) != len(new_pads):
            reasons.append("pad_count_mismatch")
        elif _has_ambiguous_pads(old_pads) or _has_ambiguous_pads(new_pads):
            reasons.append("ambiguous_pad_positions")
        else:
            used_new: set[int] = set()
            for op in old_pads:
                matches = [
                    idx for idx, np in enumerate(new_pads)
                    if idx not in used_new
                    and np["number"] == op["number"]
                    and math.hypot(op["pos_nm"][0] - np["pos_nm"][0],
                                   op["pos_nm"][1] - np["pos_nm"][1]) <= _ALIAS_POS_TOL_NM
                ]
                if len(matches) != 1:
                    reasons.append("pad_position_or_number_mismatch")
                    continue
                idx = matches[0]
                used_new.add(idx)
                np = new_pads[idx]
                if op["attr"] != np["attr"]:
                    reasons.append("pad_type_mismatch")
                if op["cu"] != np["cu"]:
                    reasons.append("pad_copper_layers_mismatch")
                if op["tech"] != np["tech"]:
                    reasons.append("pad_mask_paste_layers_mismatch")
                if op["drill"] != np["drill"] or op["drill_shape"] != np["drill_shape"]:
                    reasons.append("pad_drill_mismatch")
                if op["geometry"] != np["geometry"]:
                    reasons.append("pad_geometry_mismatch")
                if abs((op["rel_ang"] - np["rel_ang"] + 180.0) % 360.0 - 180.0) > 1e-2:
                    reasons.append("pad_orientation_mismatch")
                if (op["mask_margin"] != np["mask_margin"]
                        or op["paste_margin"] != np["paste_margin"]
                        or op["paste_ratio"] != np["paste_ratio"]):
                    reasons.append("pad_mask_paste_override_mismatch")
                if np["clearance"] is not None and np["clearance"] != op["clearance"]:
                    reasons.append("pad_clearance_mismatch")
        results.append({
            "id": cand["id"],
            "ref": cand.get("ref", ""),
            "equivalent": not reasons,
            "reasons": sorted(set(reasons)),
        })
    return {"schema": "kai.fp-alias-check/1", "results": results}


def cmd_check_fp_aliases(args):
    board = swig_runtime.load_board(pcbnew, args.board)
    with open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    _write_json_new(args.out, check_footprint_aliases(board, spec.get("candidates", [])), indent=1)
    return 0


def _write_json_new(path, data, **kw):
    """Write `path` as a new file (a temp file beside it, then os.replace): a link or hard link planted at `path`
    is replaced as a name, never written through."""
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, **kw)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _routing_holes(board):
    """Export hole envelopes from KiCad's actual geometry, including rotated slots."""
    settings = board.GetDesignSettings()
    layers = list(board.GetEnabledLayers().CuStack())
    minimum = _mm(settings.m_HoleClearance)
    result = {"minimum": minimum, "keepouts": [], "pins": []}
    for fp in board.GetFootprints():
        plated = {}
        for pad in fp.Pads():
            if not pad.HasHole():
                continue
            nc = settings.m_NetSettings.GetEffectiveNetClass(pad.GetNetname())
            clearance = hole_clearance(_clearance(pad), _clearance(fp), _mm(nc.GetClearance()), minimum)
            npth = pad.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH
            hole_layers = layers if npth else [l for l in layers if not pad.IsOnLayer(l)]
            if hole_layers:
                drill = pad.GetDrillSize()
                if drill.x == drill.y:
                    x, y = _xy(pad.GetPosition())
                    shape = ["circle", _mm(drill.x) + 2 * clearance, x, -y]
                else:
                    poly = pcbnew.SHAPE_POLY_SET()
                    pad.TransformHoleToPolygon(poly, pcbnew.FromMM(clearance), 1000, pcbnew.ERROR_OUTSIDE)
                    ring = poly.Outline(0)
                    shape = ["polygon", 0]
                    for i in range(ring.PointCount()):
                        x, y = _xy(ring.CPoint(i))
                        shape.extend((x, -y))
                result["keepouts"].append({"id": _item_key(pad), "ref": fp.GetReference(),
                                           "clearance": clearance,
                                           "layers": [board.GetLayerName(l) for l in hole_layers], "shape": shape})
            if not npth:
                # A clearance measured from copper safely bounds the hole only
                # when copper encloses it. Do not silently export exotic pads
                # whose offset/custom copper leaves part of their drill exposed.
                for layer in pad.GetLayerSet().CuStack():
                    hole = pcbnew.SHAPE_POLY_SET()
                    pad.TransformHoleToPolygon(hole, 0, 1000, pcbnew.ERROR_OUTSIDE)
                    hole.BooleanSubtract(pad.GetEffectivePolygon(layer, pcbnew.ERROR_INSIDE))
                    if hole.Area() > 0:
                        raise ValueError(f"plated hole outside pad copper: {fp.GetReference()}.{pad.GetNumber()}")
                plated[_item_key(pad)] = max(clearance, _mm(settings.m_MinClearance))
        # Match KiCad SPECCTRA_DB::FlipFOOTPRINTs, without changing the saved board.
        flipped = fp.IsFlipped()
        if flipped:
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
        try:
            for pad in fp.Pads():
                if _item_key(pad) in plated:
                    x, y = _xy(pad.GetFPRelativePosition())
                    result["pins"].append({"ref": fp.GetReference(), "pos": [x, -y],
                                           "clearance": plated[_item_key(pad)]})
        finally:
            if flipped:
                fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
    return result


def cmd_prepare(args):
    board = swig_runtime.load_board(pcbnew, args.board)
    # Rip-up does not change holes. Read their typed API before deleting copper.
    holes = _routing_holes(board)
    ripup = set(filter(None, (args.ripup_nets or "").split(",")))
    locks = {}
    removed = 0
    for t in list(board.GetTracks()):
        if t.GetNetname() in ripup:
            swig_runtime.delete_item(board, t)
            removed += 1
            continue
        locks[_item_key(t)] = t.IsLocked()
        if args.lock_others:
            t.SetLocked(True)
    if not swig_runtime.save_board(pcbnew, args.out_board, board, skip_settings=True):
        print("prepare: SaveBoard failed", file=sys.stderr)
        return 2
    # Stage matching sidecar project/rules beside out_board so reloading loads the real netclasses
    # for Specctra DSN export without letting SaveBoard mutate .kicad_pro.
    src_stem, dst_stem = os.path.splitext(args.board)[0], os.path.splitext(args.out_board)[0]
    for suffix in (".kicad_pro", ".kicad_dru"):
        src_sidecar, dst_sidecar = src_stem + suffix, dst_stem + suffix
        if os.path.isfile(src_sidecar) and os.path.abspath(src_sidecar) != os.path.abspath(dst_sidecar):
            shutil.copy2(src_sidecar, dst_sidecar)
    # Export from the saved copy so the DSN reflects exactly what was written.
    board = swig_runtime.load_board(pcbnew, args.out_board)
    if not pcbnew.ExportSpecctraDSN(board, args.dsn):
        print("prepare: ExportSpecctraDSN failed", file=sys.stderr)
        return 3
    _write_json_new(args.locks, {"ripped_nets": sorted(ripup), "removed_items": removed, "locks": locks,
                                 "holes": holes})
    emit({"removed_items": removed, "locked_items": len(locks), "dsn": args.dsn})
    return 0


def _placements(board):
    """[(KIID, x_nm, y_nm, orientation_deg, flipped, absolute pad positions in nm)] of the footprints in the board's
    order, because copied parts can share a KIID."""
    return [(_item_key(fp), fp.GetPosition().x, fp.GetPosition().y, fp.GetOrientation().AsDegrees(), fp.IsFlipped(),
             [(p.GetPosition().x, p.GetPosition().y) for p in fp.Pads()]) for fp in board.GetFootprints()]


def _restore_placements(board, before):
    """Put every footprint back where `before` (_placements of this loaded board) had it: position, orientation and
    side.

    ImportSpecctraSES re-places every footprint from the session's placement. The DSN/SES round
    trip moves them by up to tens of nm, enough to re-activate DRC exclusions keyed to exact
    marker positions."""
    restored, flipped, shift, turn = 0, [], 0.0, 0.0
    for fp, (uid, x, y, deg, side, _) in zip(board.GetFootprints(), before):
        if _item_key(fp) != uid:  # reported below
            continue
        pos, now_deg = fp.GetPosition(), fp.GetOrientation().AsDegrees()
        if (pos.x, pos.y, now_deg, fp.IsFlipped()) == (x, y, deg, side):
            continue
        shift = max(shift, math.hypot(pos.x - x, pos.y - y))
        turn = max(turn, abs((now_deg - deg + 180.0) % 360.0 - 180.0))
        if fp.IsFlipped() != side:
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            flipped.append(fp.GetReference())
        fp.SetPosition(pcbnew.VECTOR2I(x, y))
        fp.SetOrientation(pcbnew.EDA_ANGLE(deg, pcbnew.DEGREES_T))
        restored += 1
    after = _placements(board)
    return {"footprints_restored": restored, "footprint_max_shift_mm": round(shift / 1e6, 6),
            "footprint_max_rotation_deg": round(turn, 6), "footprints_flipped_back": sorted(flipped),
            "footprints_not_restored": sorted(b[0] for b, a in zip_longest(before, after) if b and a != b),
            "footprints_unknown": sorted(a[0] for b, a in zip_longest(before, after) if a and (not b or a[0] != b[0]))}


def cmd_import_ses(args):
    board = swig_runtime.load_board(pcbnew, args.board)
    placed = _placements(board)
    if not pcbnew.ImportSpecctraSES(board, args.ses):
        print("import-ses: ImportSpecctraSES failed", file=sys.stderr)
        return 2
    placement = _restore_placements(board, placed)
    if placement["footprints_not_restored"] or placement["footprints_unknown"]:
        print(f"import-ses: footprints not back at their prepared placement: {json.dumps(placement)}",
              file=sys.stderr)
        return 4
    restored = 0
    locks = {}
    if args.locks:
        with open(args.locks, encoding="utf-8") as fh:
            locks = json.load(fh)["locks"]
        for t in board.GetTracks():
            key = _item_key(t)
            if key in locks:
                t.SetLocked(bool(locks[key]))
                restored += 1
            else:
                # New copper from the router stays unlocked so it can be edited.
                t.SetLocked(False)
    stripped, stripped_nets = 0, set()
    if args.strip_new_copper_nets_file:
        with open(args.strip_new_copper_nets_file, encoding="utf-8") as fh:
            forbidden = set(json.load(fh))
        # Enforce the exclusion: drop router-added copper on nets it was told to
        # leave alone (pre-existing copper keeps its KIID and is never touched).
        for t in list(board.GetTracks()):
            if t.GetNetname() in forbidden and _item_key(t) not in locks:
                stripped_nets.add(t.GetNetname())
                swig_runtime.delete_item(board, t)
                stripped += 1
    # aSkipSettings=True: write only the .kicad_pcb so the destination project's
    # .kicad_pro (netclasses, DRC severities) is never rewritten.
    if not swig_runtime.save_board(pcbnew, args.out, board, skip_settings=True):
        print("import-ses: SaveBoard failed", file=sys.stderr)
        return 3
    emit({"restored_lock_flags": restored, "out": args.out,
          "stripped_new_items_on_forbidden_nets": stripped,
          "stripped_nets": sorted(stripped_nets), **placement})
    return 0


def cmd_strip(args):
    """Remove every track and via (zones and footprints stay). Benchmark prep only."""
    board = swig_runtime.load_board(pcbnew, args.board)
    removed = 0
    for t in list(board.GetTracks()):
        swig_runtime.delete_item(board, t)
        removed += 1
    if not swig_runtime.save_board(pcbnew, args.out, board, skip_settings=True):
        print("strip: SaveBoard failed", file=sys.stderr)
        return 2
    emit({"removed_items": removed, "out": args.out})
    return 0


def cmd_remove_items(args):
    """Remove tracks/vias by KIID, never touching protected KIIDs (pre-existing copper)."""
    board = swig_runtime.load_board(pcbnew, args.board)
    with open(args.uuids, encoding="utf-8") as fh:
        targets = set(json.load(fh))
    with open(args.protect, encoding="utf-8") as fh:
        protect = set(json.load(fh))
    removed, nets = 0, set()
    for t in list(board.GetTracks()):
        key = _item_key(t)
        if key in targets and key not in protect:
            nets.add(t.GetNetname())
            swig_runtime.delete_item(board, t)
            removed += 1
    if not swig_runtime.save_board(pcbnew, args.out, board, skip_settings=True):
        print("remove-items: SaveBoard failed", file=sys.stderr)
        return 2
    emit({"removed": removed, "nets": sorted(nets)})
    return 0


def to_nm(mm):
    """KiCad's integer nanometres nearest to a mm value; pcbnew.FromMM truncates, so 257.08 mm loses 1 nm."""
    return int(round(mm * 1e6))


def apply_placements(board, spec):
    """Apply validated {ref: [x_mm, y_mm, rotation_deg, side]} in memory; never save.

    P8 must validate its entire delta before calling. Unknown/ambiguous references
    return diagnostics without changing any footprint, as the place command does.
    """
    by_ref = {}
    for fp in board.GetFootprints():
        by_ref.setdefault(fp.GetReference(), []).append(fp)
    unknown = sorted(r for r in spec if r not in by_ref)
    ambiguous = sorted(r for r in spec if len(by_ref.get(r, [])) > 1)
    if unknown or ambiguous:
        return {"unknown_refs": unknown, "ambiguous_refs": ambiguous}
    flipped, locked = [], []
    for ref, (x, y, rot, side) in spec.items():
        fp = by_ref[ref][0]
        if fp.IsFlipped() != (side == "B"):
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            flipped.append(ref)
        fp.SetPosition(pcbnew.VECTOR2I(to_nm(x), to_nm(y)))
        fp.SetOrientationDegrees(rot)
        if fp.IsLocked():
            locked.append(ref)
    return {"placed": len(spec), "flipped": flipped, "locked_moved": locked}


def cmd_place(args):
    """Set position (mm), orientation (deg) and side (F/B) per {ref: [x, y, rot, side]}."""
    board = swig_runtime.load_board(pcbnew, args.board)
    with open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    result = apply_placements(board, spec)
    if "unknown_refs" in result:
        print(json.dumps(result), file=sys.stderr)
        return 2
    if not swig_runtime.save_board(pcbnew, args.out, board, skip_settings=True):
        print("place: SaveBoard failed", file=sys.stderr)
        return 3
    emit(result)
    return 0


def cmd_set_clearances(args):
    """Set clearance settings by KIID from {"pads"|"footprints": {kiid: mm or null}, "zones": {kiid: mm}}: the
    clearance override of a pad or footprint (null: none) and the clearance of a copper zone. The stored zone
    fills are kept (no refill), so the same copper can be judged under other settings. Unknown KIIDs fail."""
    board = swig_runtime.load_board(pcbnew, args.board)
    with open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    items = {"pads": {}, "footprints": {}, "zones": {_item_key(z): z for z in board.Zones()}}
    for fp in board.GetFootprints():
        items["footprints"][_item_key(fp)] = fp
        items["pads"].update({_item_key(pad): pad for pad in fp.Pads()})
    unknown = sorted(f"{kind}:{k}" for kind, values in spec.items() for k in values if k not in items.get(kind, {}))
    if unknown:
        print(json.dumps({"unknown_kiids": unknown}), file=sys.stderr)
        return 2
    count = 0
    for kind, values in spec.items():
        for kiid, mm in values.items():
            items[kind][kiid].SetLocalClearance(None if mm is None else to_nm(mm))
            count += 1
    if not swig_runtime.save_board(pcbnew, args.out, board, skip_settings=True):
        print("set-clearances: SaveBoard failed", file=sys.stderr)
        return 3
    emit({"set": count, "out": args.out})
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("facts")
    f.add_argument("--board", required=True)
    f.add_argument("--out", required=True)

    sm = sub.add_parser("sync-meta")
    sm.add_argument("--board", required=True)
    sm.add_argument("--out", required=True)

    ca = sub.add_parser("check-fp-aliases")
    ca.add_argument("--board", required=True)
    ca.add_argument("--spec", required=True)
    ca.add_argument("--out", required=True)

    tp = sub.add_parser("template-pads")
    tp.add_argument("--board", required=True)
    tp.add_argument("--spec", required=True)
    tp.add_argument("--out", required=True)

    geometry = sub.add_parser("geometry")
    geometry.add_argument("--board", required=True)
    geometry.add_argument("--out", required=True)
    geometry.add_argument("--request", required=True)

    pr = sub.add_parser("prepare")
    pr.add_argument("--board", required=True)
    pr.add_argument("--out-board", required=True)
    pr.add_argument("--dsn", required=True)
    pr.add_argument("--locks", required=True)
    pr.add_argument("--ripup-nets", default="")
    pr.add_argument("--lock-others", action="store_true")

    im = sub.add_parser("import-ses")
    im.add_argument("--board", required=True)
    im.add_argument("--ses", required=True)
    im.add_argument("--out", required=True)
    im.add_argument("--locks")
    im.add_argument("--strip-new-copper-nets-file")

    st = sub.add_parser("strip")
    st.add_argument("--board", required=True)
    st.add_argument("--out", required=True)

    rm = sub.add_parser("remove-items")
    rm.add_argument("--board", required=True)
    rm.add_argument("--out", required=True)
    rm.add_argument("--uuids", required=True)
    rm.add_argument("--protect", required=True)

    pl = sub.add_parser("place")
    pl.add_argument("--board", required=True)
    pl.add_argument("--spec", required=True)
    pl.add_argument("--out", required=True)

    sc = sub.add_parser("set-clearances")
    sc.add_argument("--board", required=True)
    sc.add_argument("--spec", required=True)
    sc.add_argument("--out", required=True)

    args = p.parse_args(argv)
    from pcb_geometry_ops import cmd_geometry, cmd_template_pads

    return {"facts": cmd_facts, "sync-meta": cmd_sync_meta, "check-fp-aliases": cmd_check_fp_aliases,
            "template-pads": cmd_template_pads, "geometry": cmd_geometry, "prepare": cmd_prepare,
            "import-ses": cmd_import_ses, "strip": cmd_strip, "remove-items": cmd_remove_items,
            "place": cmd_place, "set-clearances": cmd_set_clearances}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
