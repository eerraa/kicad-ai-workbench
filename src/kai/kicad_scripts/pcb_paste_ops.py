"""Paste and mask openings and via filling of a board copy for kai pcb assembly and lands; run only by KiCad's
Python, saves no board.

    <KiCad python> pcb_paste_ops.py --board IN.kicad_pcb --out OUT.json

TransformShapeToPolygon ignores the paste margin. _apply_margin follows what KiCad 10.0.7 plots on a paste layer:
circles and ovals change their size by twice the margin, rectangles only when no side grows (growing ones get round
corners), rounded rectangles also change their radius by an equal margin and keep the radius ratio otherwise. Other
shapes with a margin, dashed and hatched shapes, and paste that is neither a pad, a shape, a text nor a zone fill are
"unsupported" with their bounding box. KiCad draws the round corners of chamfered pads and those that an expansion
gives trapezoid and custom pads with chords of up to the board's maximum error, which tolerance_mm of the row includes.

"mask" holds the same rows for the mask layers. KiCad 10.0.7 plots a pad's mask opening as the pad shape offset by the
effective mask expansion, with round corners; only a chamfered rectangle that shrinks is resized instead. Vias and
tracks have an opening on the faces where they are not covered. An outline whose stroke a negative expansion uses up has
none. A polygon with arcs that shrinks is "unsupported": KiCad leaves its arcs where they are.
With a minimum web (min_width_mm) KiCad plots other openings: it widens tracks by twice their expansion and shapes by
none, draws dashes solid and merges openings that are closer. "plot" then holds KiCad's own plot of both layers, one row
per region, and the rows of the items only tell whose openings these are. It is null without a minimum web. Arcs in a
saved zone fill become chords first (0.0005 mm): KiCad cannot merge curved outlines and would plot a torn one.
"""
import argparse
import os
import re
import sys

import pcbnew

from kicad_ops import _item_key, _mm, _write_json_new
from pcb_geometry_ops import polygons, swig_runtime

MAX_ERROR = 1000  # nm: stated deviation of curved openings, inside
CHORD = 400  # nm: what they are drawn with. KiCad rounds the number of chords, and an offset shape has them twice
SIDES = {"F": (pcbnew.F_Paste, pcbnew.F_Cu), "B": (pcbnew.B_Paste, pcbnew.B_Cu)}
MASKS = {"F": (pcbnew.F_Mask, pcbnew.F_Cu), "B": (pcbnew.B_Mask, pcbnew.B_Cu)}


def _apply_margin(pad, copper, margin):
    """Resize the in-memory pad to its opening: True, False when nothing is left, None when it is not exact."""
    x, y = margin
    if not x and not y:
        return True
    shape, size = pad.GetShape(copper), pad.GetSize(copper)
    if shape not in (pcbnew.PAD_SHAPE_CIRCLE, pcbnew.PAD_SHAPE_OVAL, pcbnew.PAD_SHAPE_RECT,
                     pcbnew.PAD_SHAPE_ROUNDRECT) or (shape == pcbnew.PAD_SHAPE_RECT and max(x, y) > 0):
        return None
    if size.x + 2 * x <= 0 or size.y + 2 * y <= 0:
        return False
    radius, ratio = pad.GetRoundRectCornerRadius(copper), pad.GetRoundRectRadiusRatio(copper)
    pad.SetSize(copper, pcbnew.VECTOR2I(size.x + 2 * x, size.y + 2 * y))
    if shape == pcbnew.PAD_SHAPE_ROUNDRECT:
        if x == y:
            pad.SetRoundRectCornerRadius(copper, max(radius + x, 0))
        else:
            pad.SetRoundRectRadiusRatio(copper, ratio)
    return True


def _unsupported(item, side, reason, grow=0):
    box = item.GetBoundingBox()
    return {"id": _item_key(item), "side": side, "reason": reason, "box": [
        _mm(v) for v in (box.GetLeft() - grow, box.GetTop() - grow, box.GetRight() + grow, box.GetBottom() + grow)]}


def _opening(item, side, owner, kind, margin, poly, chords=0):
    return {"id": _item_key(item), "footprint": owner and _item_key(owner), "kind": kind, "side": side,
            "margin_mm": [_mm(v) for v in margin], "tolerance_mm": _mm(MAX_ERROR + chords), "polygons": polygons(poly)}


def _chords(item, copper, margin):
    """Deviation of KiCad's own round corners (module docstring)."""
    rounded = False
    if item.GetClass() == "PAD":
        shape = item.GetShape(copper)
        rounded = shape == pcbnew.PAD_SHAPE_CHAMFERED_RECT or margin and shape in (
            pcbnew.PAD_SHAPE_TRAPEZOID, pcbnew.PAD_SHAPE_CUSTOM)
    return item.GetBoard().GetDesignSettings().m_MaxError if rounded else 0


def _dashed(shape):
    """KiCad hands out no line style, but shapes that differ only there compare as its number: default 0, solid 1."""
    blank, styled = pcbnew.PCB_SHAPE(), pcbnew.PCB_SHAPE()
    styled.SetStroke(shape.GetStroke())
    styled.SetWidth(blank.GetWidth())
    return styled.Compare(blank) > 1


def _artwork(item, layer, margin=0, solid=False):
    """(polygons, None) of a shape, text or zone fill, or (None, what) for one whose plot is not reproduced here."""
    cls, poly = item.GetClass(), pcbnew.SHAPE_POLY_SET()
    if cls == "PCB_SHAPE":
        if not solid and (_dashed(item) or item.IsHatchedFill()):
            return None, "dashed or hatched shape"
        stroke = item.GetWidth() + 2 * margin
        if stroke <= 0 and not item.IsSolidFill():
            return poly, None
        if stroke < 0:
            if item.GetShape() == pcbnew.SHAPE_T_POLY and item.GetPolyShape().ArcCount():
                return None, "polygon with arcs and a negative margin"
            # KiCad 10.0.7 shrinks the bare outline, a rectangle by all that the stroke lacks, other shapes by half.
            item.TransformShapeToPolygon(poly, layer, -item.GetWidth() // 2, CHORD, pcbnew.ERROR_INSIDE)
            poly.Inflate(stroke if item.GetShape() == pcbnew.SHAPE_T_RECTANGLE else stroke // 2,
                         pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, item.GetBoard().GetDesignSettings().m_MaxError)
        else:
            item.TransformShapeToPolygon(poly, layer, margin, CHORD, pcbnew.ERROR_INSIDE)
    elif cls in ("PCB_TEXT", "PCB_FIELD"):
        item.TransformTextToPolySet(poly, 0, CHORD, pcbnew.ERROR_INSIDE)
    elif cls == "ZONE":
        if not item.GetIsRuleArea() and item.HasFilledPolysForLayer(layer):
            poly.Append(item.GetFilledPolysList(layer))
    else:
        return None, cls
    return poly, None


def _mask_opening(pad, layer, copper, margin):
    poly = pcbnew.SHAPE_POLY_SET()
    size = pcbnew.VECTOR2I(pad.GetSize(copper))
    resized = margin < 0 and pad.GetShape(copper) == pcbnew.PAD_SHAPE_CHAMFERED_RECT
    if resized:
        pad.SetSize(copper, pcbnew.VECTOR2I(size.x + 2 * margin, size.y + 2 * margin))
    pad.TransformShapeToPolygon(poly, layer, 0, CHORD, pcbnew.ERROR_INSIDE)
    if resized:
        pad.SetSize(copper, size)
    elif margin:
        poly.Inflate(margin, pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, CHORD)
    return poly


def _mask_plot(board, artwork, folder):
    """KiCad's Gerber plot of both mask layers. With a minimum web it consists of filled regions only."""
    rows = []
    for side, (layer, _) in MASKS.items():
        for item, _ in artwork:
            if item.GetClass() == "ZONE" and item.HasFilledPolysForLayer(layer):
                item.GetFilledPolysList(layer).ClearArcs()
        plot = pcbnew.PLOT_CONTROLLER(board)
        plot.GetPlotOptions().SetOutputDirectory(folder)
        plot.SetLayer(layer)
        if not (plot.OpenPlotfile(f"{side}_Mask", pcbnew.PLOT_FORMAT_GERBER, "") and plot.PlotLayer()):
            raise RuntimeError(f"KiCad could not plot the mask of side {side}")
        path = plot.GetPlotFileName()
        plot.ClosePlot()
        drawn, inside = pcbnew.SHAPE_POLY_SET(), False
        with open(path, encoding="utf-8") as fh:
            for line in map(str.strip, fh):
                if line in ("G36*", "G37*"):
                    inside = line == "G36*"
                elif inside and (point := re.fullmatch(r"X(-?\d+)Y(-?\d+)D0([12])\*", line)):
                    if point[3] == "2":
                        drawn.NewOutline()
                    drawn.Append(int(point[1]), -int(point[2]))  # nm, y up
                elif inside and line != "G01*" or re.search(r"D0[13]\*$", line):
                    raise RuntimeError(f"unexpected line in the mask plot of side {side}: {line}")
        rows += [{"id": pcbnew.LSET.Name(layer), "kind": "plot", "side": side, "tolerance_mm": _mm(MAX_ERROR),
                  "polygons": [polygon]} for polygon in polygons(drawn)]
    return rows


def extract_mask(board, artwork, folder):
    """Mask openings of pads, vias, tracks and the given (item, footprint) artwork, and the plot (module docstring)."""
    web = board.GetDesignSettings().m_SolderMaskMinWidth
    out = {"min_width_mm": _mm(web), "plot": _mask_plot(board, artwork, folder) if web else None, "openings": [],
           "unsupported": []}
    pads = [(pad, fp) for fp in board.GetFootprints() for pad in fp.Pads()]
    for item, owner in [*pads, *((track, None) for track in board.GetTracks()), *artwork]:
        cls = item.GetClass()
        kind = {"PAD": "pad", "PCB_VIA": "via", "PCB_TRACK": "track", "PCB_ARC": "track"}.get(cls, "graphic")
        for side, (layer, copper) in MASKS.items():
            if not item.IsOnLayer(layer) or (cls in ("PCB_TEXT", "PCB_FIELD") and not item.IsVisible()):
                continue
            margin, unknown = 0, None
            if kind == "pad":
                margin = item.GetSolderMaskExpansion(layer)
                poly = _mask_opening(item, layer, copper, margin)
            elif kind in ("via", "track"):
                margin, poly = item.GetSolderMaskExpansion(), pcbnew.SHAPE_POLY_SET()
                # On the mask layer KiCad adds the expansion of a track once more.
                item.TransformShapeToPolygon(poly, layer if web else copper, margin, CHORD, pcbnew.ERROR_INSIDE)
            else:
                if not web and cls == "PCB_SHAPE" and item.IsOnCopperLayer():
                    margin = item.GetSolderMaskExpansion()
                poly, unknown = _artwork(item, layer, margin, solid=bool(web))
            if unknown:
                out["unsupported"].append(_unsupported(
                    item, side, f"a mask opening drawn by a {unknown} is not measured", max(margin, 0)))
            else:
                chords = 0 if web else _chords(item, copper, margin)  # the plot has them already
                out["openings"].append(_opening(item, side, owner, kind, (margin, margin), poly, chords))
    return out


def extract(board, folder):
    """Everything above; `folder` takes KiCad's plot files."""
    out = {"kicad_version": pcbnew.Version(), "tolerance": _mm(MAX_ERROR), "openings": [], "unsupported": [],
           "vias": {}}
    items = [(item, None) for item in [*board.GetDrawings(), *board.Zones()]]
    for fp in board.GetFootprints():
        items += [(item, fp) for item in [*fp.GraphicalItems(), *fp.GetFields(), *fp.Zones()]]
        for pad in fp.Pads():
            for side, (layer, copper) in SIDES.items():
                if not pad.IsOnLayer(layer):
                    continue
                effective = pad.GetSolderPasteMargin(layer)
                margin = effective.x, effective.y
                size, ratio = pcbnew.VECTOR2I(pad.GetSize(copper)), pad.GetRoundRectRadiusRatio(copper)
                exact = _apply_margin(pad, copper, margin)
                if exact is None:
                    out["unsupported"].append(_unsupported(
                        pad, side, "KiCad's paste margin cannot be applied exactly to this pad shape", max(*margin, 0)))
                elif exact:
                    poly = pcbnew.SHAPE_POLY_SET()
                    pad.TransformShapeToPolygon(poly, layer, 0, CHORD, pcbnew.ERROR_INSIDE)
                    out["openings"].append(_opening(pad, side, fp, "pad", margin, poly, _chords(pad, copper, 0)))
                pad.SetSize(copper, size)  # the other side of a through pad starts from the same shape
                pad.SetRoundRectRadiusRatio(copper, ratio)
    for item, owner in items:
        for side, (layer, _) in SIDES.items():
            cls = item.GetClass()
            if not item.IsOnLayer(layer) or (cls in ("PCB_TEXT", "PCB_FIELD") and not item.IsVisible()):
                continue
            poly, unknown = _artwork(item, layer)
            if unknown:
                out["unsupported"].append(_unsupported(item, side, f"paste drawn by a {unknown} is not measured"))
            else:
                out["openings"].append(_opening(item, side, owner, "graphic", (0, 0), poly))
    out["mask"] = extract_mask(board, items, folder)

    settings = board.GetDesignSettings()
    filling = {pcbnew.FILLING_MODE_FILLED: True, pcbnew.FILLING_MODE_NOT_FILLED: False,
               pcbnew.FILLING_MODE_FROM_BOARD: bool(settings.m_FillVias)}
    capping = {pcbnew.CAPPING_MODE_CAPPED: True, pcbnew.CAPPING_MODE_NOT_CAPPED: False,
               pcbnew.CAPPING_MODE_FROM_BOARD: bool(settings.m_CapVias)}
    for via in board.GetTracks():
        if via.GetClass() == "PCB_VIA":
            out["vias"][_item_key(via).lower()] = {"filled": filling.get(via.GetFillingMode()),
                                                   "capped": capping.get(via.GetCappingMode())}
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--board", required=True)
    p.add_argument("--out", required=True)
    args = p.parse_args()
    _write_json_new(args.out, extract(swig_runtime.load_board(pcbnew, args.board),
                                       os.path.dirname(os.path.abspath(args.out))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
