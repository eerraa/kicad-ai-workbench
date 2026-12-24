"""SVG/PNG pictures of canonical PCB geometry (diagnostic; P3).

Public API (CLI wiring and output-folder allocation belong to P10):
  render(geometry, *, fills, px_per_mm, out_dir, formats=("svg", "png"), window=None, layers=None, nets=None,
         exclude_nets=None, refs=None, kinds=None, highlight_refs=None, highlight=None, overlay=None,
         max_side=8192, max_pixels=16_000_000, budgets=Budgets()) -> P1 result envelope kai.pcb-render/1

Inputs, filters, fill state and refusals are pcb_query's (the same selection: an item is drawn when the
query lists it); kinds may also name "outline" (the board outline with its cut-outs). The window
defaults to the bounds of the board outline (an error when there is none). Completeness covers what the
call consumes: the selected kinds, the pads of footprints (matched in the window through their pads'
copper) and the outline when it frames the picture. out_dir is an existing empty
folder that P10 allocates with pcb_io.allocate_output; render.svg / render.png are created there
exclusively, nothing else is written (no temporary files: MuPDF rasterizes the SVG from memory).

Picture: the window in board millimetres maps to ceil(width * px_per_mm) x ceil(height * px_per_mm)
pixels; more than max_side pixels on a side or max_pixels in total is refused (incomplete) before
anything is drawn. Copper layers are drawn back to front: zone fills, tracks, pads, vias, copper
graphics. Filled polygons keep their holes (even-odd paths) and are clipped exactly to the window;
stroked items (tracks, outline, courtyards) are clipped by the picture's viewport. Arcs are true SVG
arcs from their stored start/mid/end. Every element carries an XML-escaped <title> (kind, UUID, net,
reference). highlight_refs outlines, within the drawn selection, the courtyards of the listed footprints
and their pads on the pads' drawn layers ("highlighted" lists the footprints that got an outline). highlight
marks chosen places: {"ids": [UUID], "polylines": [[[x, y], ...]], "labels": [text]}, every key optional; labels names
each polyline in its title. ids outlines those items
of the geometry (unknown ones are refused; one the selection does not draw is listed under "not_drawn"), polylines are
stroked as given in board mm, whatever the filters. overlay
is a successful full-detail kai.pcb-diff/1 result whose base or new board hash is this geometry's: its
changed copper (pcb_diff.changed_copper) that the kinds, layers, nets, exclude_nets and refs filters keep
(refs by the record's owning footprint; the viewport clips it to the window) is outlined, green for the
new side (added, after) and dashed red for the old side (removed, before); modified and fill-only copper
shows both.
data: {"window", "px_per_mm", "width_px", "height_px", "fills", "filters", "counts", "highlighted",
"highlight": {"ids", "not_drawn", "polylines"} or null, "overlay", "files": [{"name", "format", "bytes", "sha256"}]}.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import struct
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import shapely
from shapely.geometry import box

from . import core
from .pcb_contract import ContractError, _list, _object, _point, _text, _uuid
from .pcb_diff import _arc, changed_copper
from .pcb_query import (KINDS, Budgets, BudgetExceeded, admits, check_budgets, check_filters, execute, item_copper,
                        load, names, number, polygons, record_copper, required_kinds, select, selected_fills, stroke)


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def _load_cairosvg():
    """Import cairosvg lazily, exposing KiCad's bundled cairo DLL directory on Windows when available."""
    if os.name == "nt" and core.KICAD_BIN.is_dir():
        cur_path = os.environ.get("PATH", "")
        kbin = str(core.KICAD_BIN)
        if kbin.casefold() not in cur_path.casefold():
            os.environ["PATH"] = kbin + os.pathsep + cur_path
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(kbin)
            except OSError:
                pass
    import cairosvg  # type: ignore
    return cairosvg


def available_png_renderer() -> str | None:
    """Return the active optional SVG-to-PNG backend name ('cairosvg' or 'pymupdf'), or None."""
    try:
        cs = _load_cairosvg()
        return f"cairosvg {getattr(cs, '__version__', '')}".strip()
    except Exception:
        pass
    try:
        import pymupdf  # type: ignore
        return f"pymupdf {getattr(pymupdf, '__version__', '')} (AGPL-3.0)".strip()
    except Exception:
        return None


def _rasterize_svg_to_png(svg_bytes: bytes, width_px: int, height_px: int) -> bytes:
    """Rasterize SVG bytes to exact `(width_px, height_px)` PNG using optional CairoSVG (preferred) or PyMuPDF."""
    try:
        cairosvg = _load_cairosvg()
    except Exception:
        cairosvg = None
    if cairosvg is not None:
        png = cairosvg.svg2png(bytestring=svg_bytes, output_width=width_px, output_height=height_px)
        dims = _png_dimensions(png)
        if dims != (width_px, height_px):
            raise ContractError("/png", f"CairoSVG drew {dims}, expected {width_px} x {height_px}")
        return png
    try:
        import pymupdf  # type: ignore
    except ImportError:
        raise ContractError(
            "/png",
            "PNG rendering requires optional cairosvg (with KiCad cairo DLL) or pymupdf; "
            "pass --formats svg or install an optional renderer extra",
        ) from None
    pixmap = pymupdf.open(stream=svg_bytes, filetype="svg")[0].get_pixmap(alpha=False)
    if (pixmap.width, pixmap.height) != (width_px, height_px):
        raise ContractError("/png", f"MuPDF drew {pixmap.width} x {pixmap.height} px, "
                                    f"expected {width_px} x {height_px}")
    return pixmap.tobytes("png")


VERSION = "kai.pcb-render/1"
RENDER_KINDS = KINDS + ("outline",)
FORMATS = ("svg", "png")
BACKGROUND = "#101418"
PALETTE = ("#c83434", "#d2a03c", "#3cb45a", "#a050c8", "#3c96c8", "#c8648c", "#78a032", "#3434c8")
OVERLAY = {"new": "#40ff40", "old": "#ff4040"}
HIGHLIGHT = "#ffff00"


def _colour(layers, layer):
    if layer == layers[-1] and len(layers) > 1:
        return PALETTE[-1]
    return PALETTE[layers.index(layer) % (len(PALETTE) - 1)]


def _n(value):
    return f"{value:.6f}".rstrip("0").rstrip(".") if value else "0"


def _ring(coords):
    points = list(coords)[:-1]
    return "M " + " L ".join(f"{_n(x)} {_n(y)}" for x, y in points) + " Z"


def _polygon_path(poly):
    return " ".join(_ring(r.coords) for r in (poly.exterior, *poly.interiors))


def _parts(geom):
    """Polygon parts of a (clipped) shapely geometry."""
    if geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    return [p for g in getattr(geom, "geoms", ()) for p in _parts(g)]


def _title(*parts):
    return "<title>" + escape(" ".join(str(p) for p in parts if p is not None and p != ""), {'"': "&quot;"}) \
        + "</title>"


def _arc_path(track):
    (_, _), radius, sweep = _arc(track)
    (sx, sy), (ex, ey) = track["start"], track["end"]
    return (f"M {_n(sx)} {_n(sy)} A {_n(radius)} {_n(radius)} 0 {int(abs(sweep) > math.pi)} {int(sweep > 0)} "
            f"{_n(ex)} {_n(ey)}")


class _Svg:
    def __init__(self, window, width_px, height_px, px_per_mm):
        x0, y0, x1, y1 = window
        self.window, self.clip, self.hair = window, box(*window), 1.5 / px_per_mm
        self.parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                      f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_px}" height="{height_px}" '
                      f'viewBox="{_n(x0)} {_n(y0)} {_n(x1 - x0)} {_n(y1 - y0)}" preserveAspectRatio="xMinYMin">',
                      _title("kai pcb render"),
                      f'<rect x="{_n(x0)}" y="{_n(y0)}" width="{_n(x1 - x0)}" height="{_n(y1 - y0)}" '
                      f'fill="{BACKGROUND}"/>']

    def open(self, name, **attributes):
        attrs = "".join(f" {k.replace('_', '-')}={quoteattr(str(v))}" for k, v in attributes.items())
        self.parts.append(f"<g id={quoteattr(name)}{attrs}>")

    def close(self):
        self.parts.append("</g>")

    def fill(self, polys, title):
        """Filled polygons with holes, clipped exactly to the window, in the group's fill colour."""
        for poly in polys:
            for part in _parts(poly.intersection(self.clip)):
                self.parts.append(f'<path d="{_polygon_path(part)}" fill-rule="evenodd" stroke="none">{title}</path>')

    def outline(self, polys, title, colour, width=None, dash=False):
        """Stroked polygon boundaries (holes included), clipped by the viewport."""
        dashes = f' stroke-dasharray="{_n(4 * self.hair)} {_n(2 * self.hair)}"' if dash else ""
        for poly in polys:
            self.parts.append(f'<path d="{_polygon_path(poly)}" fill="none" stroke="{colour}" '
                              f'stroke-width="{_n(width or self.hair)}"{dashes}>{title}</path>')

    def track(self, track, title, colour, width=None, dash=False):
        """A track's centreline stroked with its width (round ends), or a thin outline stroke."""
        d = (f"M {_n(track['start'][0])} {_n(track['start'][1])} L {_n(track['end'][0])} {_n(track['end'][1])}"
             if track["kind"] == "segment" else _arc_path(track))
        dashes = f' stroke-dasharray="{_n(4 * self.hair)} {_n(2 * self.hair)}"' if dash else ""
        self.parts.append(f'<path d="{d}" fill="none" stroke="{colour}" stroke-width="{_n(width or track["width"])}" '
                          f'stroke-linecap="round" stroke-linejoin="round"{dashes}>{title}</path>')

    def polyline(self, points, title, colour):
        d = "M " + " L ".join(f"{_n(x)} {_n(y)}" for x, y in points)
        self.parts.append(f'<path d="{d}" fill="none" stroke="{colour}" stroke-width="{_n(2 * self.hair)}" '
                          f'stroke-linejoin="round">{title}</path>')

    def marker(self, pos, title, colour):
        self.parts.append(f'<circle cx="{_n(pos[0])}" cy="{_n(pos[1])}" r="{_n(3 * self.hair)}" fill="none" '
                          f'stroke="{colour}" stroke-width="{_n(self.hair)}">{title}</circle>')

    def text(self):
        return "\n".join(self.parts + ["</svg>", ""])


def _load_overlay(value, geometry, hashes, budgets):
    """(changed-copper selection, side of this geometry) of a P4 diff result bound to this board."""
    hashes.setdefault("overlay", None)
    if isinstance(value, (str, Path)):
        if Path(value).stat().st_size > budgets.max_input_bytes:
            raise BudgetExceeded("overlay JSON exceeds max_input_bytes")
        raw = Path(value).read_bytes()
        result = json.loads(raw.decode("utf-8"))
    elif isinstance(value, dict):
        result = value
        raw = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    else:
        raise ContractError("/overlay", "expected a kai.pcb-diff/1 result or its JSON path")
    hashes["overlay"] = hashlib.sha256(raw).hexdigest()
    try:
        selection = changed_copper(result)
    except ContractError as exc:
        raise ContractError("/overlay" + exc.path, exc.reason) from None
    board = geometry["provenance"]["input_hashes"].get("board")
    sides = [s for s in ("new", "base") if board and result["input_hashes"].get(f"{s}/board") == board]
    if not sides:
        raise ContractError("/overlay/input_hashes", "the diff compares no board with this geometry's board hash")
    if selection["tolerance"] != geometry["provenance"]["tolerance"]:
        raise ContractError("/overlay/data/tolerance", "the diff was computed at another extraction tolerance")
    return selection, sides[0]


def check_highlight(value):
    """Structural check of the highlight input (module docstring)."""
    _object(value, "/highlight", (), ("ids", "polylines", "labels"))
    for i, uid in enumerate(_list(value.get("ids", []), "/highlight/ids")):
        _uuid(uid, f"/highlight/ids/{i}")
    for i, line in enumerate(_list(value.get("polylines", []), "/highlight/polylines")):
        if len(_list(line, f"/highlight/polylines/{i}")) < 2:
            raise ContractError(f"/highlight/polylines/{i}", "expected at least two points")
        for k, point in enumerate(line):
            _point(point, f"/highlight/polylines/{i}/{k}")
    for i, label in enumerate(_list(value.get("labels", []), "/highlight/labels")):
        _text(label, f"/highlight/labels/{i}")
    if "labels" in value and len(value["labels"]) != len(value.get("polylines", [])):
        raise ContractError("/highlight/labels", "expected one label per polyline")
    return value


def write_highlight(folder, value, name="highlight.json"):
    """Write a highlight input into a result's new folder; its entry of data.files."""
    raw = json.dumps(value, indent=1).encode()
    with (Path(folder) / name).open("xb") as stream:
        stream.write(raw)
    return {"name": name, "format": "json", "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _draw_highlight(svg, value, geometry, hits, clock, budgets):
    """Outline the listed items the selection draws and stroke the given polylines."""
    wanted = {uid.lower() for uid in value.get("ids", [])}
    known = {item["id"].lower() for kind in KINDS for item in geometry.get(kind, [])}
    if wanted - known:
        raise ContractError("/highlight/ids", "unknown in the geometry: " + ", ".join(sorted(wanted - known)))
    svg.open("highlight items")
    drawn, tolerance = {}, geometry["provenance"]["tolerance"]
    for kind, item, selected, _, hit_layers, _ in hits:
        clock.check()
        uid, title = item["id"].lower(), _title("highlight", kind, item["id"])
        if uid not in wanted:
            continue
        drawn[uid] = item["id"]
        if kind == "tracks":
            svg.outline([stroke(item, tolerance, budgets)], title, HIGHLIGHT, 2 * svg.hair)
        elif kind == "footprints":
            svg.outline([p for rings in item["courtyards"].values() for p in polygons(rings)], title, HIGHLIGHT,
                        2 * svg.hair)
            svg.marker(item["pos"], title, HIGHLIGHT)
        elif kind == "non_copper_pads":
            svg.marker(item["pos"], title, HIGHLIGHT)
        elif kind == "zones":
            svg.outline(polygons(item["outline"]), title, HIGHLIGHT, 2 * svg.hair)
        else:
            copper = item_copper(kind, item, selected, tolerance, budgets)
            for layer in hit_layers:
                svg.outline(copper[layer], title, HIGHLIGHT, 2 * svg.hair)
    lines = value.get("polylines", [])
    for line, label in zip(lines, value.get("labels") or ["highlight path"] * len(lines)):
        svg.polyline(line, _title(label), HIGHLIGHT)
    svg.close()
    return {"ids": sorted(drawn.values()), "not_drawn": sorted(wanted - set(drawn)),
            "polylines": len(value.get("polylines", []))}


def render(geometry, *, fills, px_per_mm, out_dir, formats=FORMATS, window=None, layers=None, nets=None,
           exclude_nets=None, refs=None, kinds=None, highlight_refs=None, highlight=None, overlay=None,
           max_side=8192, max_pixels=16_000_000, budgets=Budgets()) -> dict:
    """Draw the query selection of a canonical geometry as SVG and/or PNG (module docstring)."""
    filters = check_filters(fills=fills, window=window, layers=layers, nets=nets, exclude_nets=exclude_nets,
                            refs=refs, kinds=kinds, allowed_kinds=RENDER_KINDS)
    px_per_mm = number(px_per_mm, "px_per_mm")
    shown_refs = names(highlight_refs, "highlight_refs")
    if highlight is not None:
        check_highlight(highlight)
    if (not isinstance(formats, (list, tuple)) or not formats or len(set(formats)) != len(formats)
            or set(formats) - set(FORMATS)):
        raise ContractError("/parameters/formats", "expected a nonempty list of 'svg' and/or 'png'")
    for name, value in (("max_side", max_side), ("max_pixels", max_pixels)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ContractError("/parameters/" + name, "expected a positive integer")
    if not isinstance(out_dir, (str, Path)):
        raise ContractError("/parameters/out_dir", "expected the path of an existing empty folder")
    parameters = dict(filters, px_per_mm=px_per_mm, formats=sorted(formats), highlight_refs=shown_refs,
                      highlight=highlight,
                      overlay=None if overlay is None else "inline" if isinstance(overlay, dict) else str(overlay),
                      max_side=max_side, max_pixels=max_pixels, out_dir=str(out_dir), budgets=check_budgets(budgets))
    kinds_used = filters["kinds"] or RENDER_KINDS

    def compute(clock, hashes, warnings):
        folder = Path(out_dir)
        if not folder.is_dir() or any(folder.iterdir()):
            raise ContractError("/parameters/out_dir", "expected an existing empty folder")
        # The selection always has a window (footprints then consume their pads); the automatic one the outline.
        consumed = required_kinds(kinds_used, windowed=True, nets=filters["nets"])
        g = load(geometry, "geometry", consumed + (["outline"] if filters["window"] is None else []), hashes, budgets)
        filters["fills"] = parameters["fills"] = selected_fills(g, fills)
        clock.check()
        tolerance = g["provenance"]["tolerance"]
        refs_present = {fp["ref"] for fp in g["footprints"]}
        unknown = sorted(set(shown_refs or ()) - refs_present)
        if unknown:
            raise ContractError("/parameters/highlight_refs", "unknown in the geometry: " + ", ".join(unknown))
        win = filters["window"]
        if win is None:
            if not g["outline"]:
                raise ContractError("/parameters/window", "the geometry has no board outline; give a window")
            win = list(shapely.union_all(polygons(g["outline"])).bounds)
        width_px = math.ceil((win[2] - win[0]) * px_per_mm)
        height_px = math.ceil((win[3] - win[1]) * px_per_mm)
        if max(width_px, height_px) > max_side or width_px * height_px > max_pixels:
            raise BudgetExceeded(f"picture of {width_px} x {height_px} px exceeds max_side {max_side} or "
                                 f"max_pixels {max_pixels}")
        selection, side = _load_overlay(overlay, g, hashes, budgets) if overlay is not None else (None, None)
        hits = select(g, dict(filters, window=win), clock, budgets, RENDER_KINDS)
        svg = _Svg(win, width_px, height_px, px_per_mm)
        counts = dict.fromkeys(kinds_used, 0)
        for kind, *_ in hits:
            counts[kind] += 1
        if "outline" in kinds_used:
            svg.open("outline")
            svg.outline(polygons(g["outline"]), _title("board outline"), "#e6e650")
            svg.close()
            counts["outline"] = len(g["outline"])
        for layer in reversed(g["layers"]):
            if filters["layers"] is not None and layer not in filters["layers"]:
                continue
            colour = _colour(g["layers"], layer)
            svg.open("copper " + layer, fill=colour, fill_opacity=0.8, stroke_opacity=0.8)
            for drawn in ("zones", "tracks", "pads", "vias", "copper_graphics"):
                for kind, item, selected, ref, hit_layers, fill_layers in hits:
                    clock.check()
                    if kind != drawn or layer not in (fill_layers if kind == "zones" else hit_layers):
                        continue
                    title = _title(kind, item["id"], "net=" + json.dumps(item["net"]), ref)
                    if kind == "tracks":
                        svg.track(item, title, colour)
                    else:
                        svg.fill(item_copper(kind, item, selected, tolerance, budgets)[layer], title)
            svg.close()
        svg.open("zone outlines")
        for kind, item, _, ref, hit_layers, _ in hits:
            if kind == "zones":
                svg.outline(polygons(item["outline"]), _title(kind, item["id"], "net=" + json.dumps(item["net"]),
                                                              ref, ",".join(hit_layers)),
                            _colour(g["layers"], hit_layers[0]), dash=True)
        svg.close()
        svg.open("footprints")
        for kind, item, _, ref, _, _ in hits:
            if kind == "footprints":
                svg.outline([p for rings in item["courtyards"].values() for p in polygons(rings)],
                            _title(kind, item["id"], item["ref"]), "#d0d0d0")
            elif kind == "non_copper_pads":
                svg.marker(item["pos"], _title(kind, item["id"], ref, item["number"]), "#a0a0a0")
        svg.close()
        highlighted = []
        if shown_refs:
            # Only what the selection draws: listed footprints' courtyards and their pads on their hit layers.
            svg.open("highlight")
            footprints, shown = {fp["id"].lower(): fp for fp in g["footprints"]}, {}
            for kind, item, selected, ref, hit_layers, _ in hits:
                if kind == "footprints" and item["ref"] in shown_refs:
                    svg.outline([p for rings in item["courtyards"].values() for p in polygons(rings)],
                                _title("highlight", item["id"], item["ref"]), "#ffff00", width=3 * svg.hair)
                    shown[item["id"]] = item["ref"]
                elif kind == "pads" and ref in shown_refs:
                    copper = item_copper("pads", item, selected, tolerance, budgets)
                    for layer in hit_layers:
                        svg.outline(copper[layer], _title("highlight pad", item["id"], item["number"]), "#ffff00",
                                    width=2 * svg.hair)
                    owner = footprints[item["footprint"].lower()]
                    shown[owner["id"]] = owner["ref"]
            highlighted = [{"id": i, "ref": r} for i, r in sorted(shown.items())]
            svg.close()
        marked = None if highlight is None else _draw_highlight(svg, highlight, g, hits, clock, budgets)
        overlay_data = None
        if selection is not None:
            svg.open("overlay")
            drawn = {"new": 0, "old": 0}
            refs_of = {fp["id"].lower(): fp["ref"] for fp in g["footprints"]}
            for cls, states in (("added", ("after",)), ("removed", ("before",)), ("modified", ("before", "after")),
                                ("fill_only", ("before", "after"))):
                for entry in selection[cls]:
                    for state in states:
                        clock.check()
                        rec, tone = entry[state], "new" if state == "after" else "old"
                        owner = refs_of.get((rec.get("footprint") or "").lower())
                        if entry["kind"] not in kinds_used or not admits(filters, entry["kind"], rec["net"], owner):
                            continue
                        title = _title("overlay", cls, state, entry["kind"], entry["id"])
                        if entry["kind"] == "tracks":
                            if filters["layers"] is None or rec["layer"] in filters["layers"]:
                                svg.track(rec, title, OVERLAY[tone], width=2 * svg.hair, dash=tone == "old")
                                drawn[tone] += 1
                            continue
                        for layer, polys in record_copper(entry["kind"], rec, tolerance, budgets).items():
                            if filters["layers"] is None or layer in filters["layers"]:
                                svg.outline(polys, title, OVERLAY[tone], width=2 * svg.hair, dash=tone == "old")
                                drawn[tone] += bool(polys)
            svg.close()
            overlay_data = {"geometry_side": side, "fills": selection["fills"], "drawn": drawn,
                            "entries": {c: len(selection[c]) for c in ("added", "removed", "modified", "fill_only")}}
        text = svg.text().encode("utf-8")
        outputs = {}
        if "svg" in formats:
            outputs["render.svg"] = ("svg", text)
        if "png" in formats:
            clock.check()
            outputs["render.png"] = ("png", _rasterize_svg_to_png(text, width_px, height_px))
        files = []
        for name, (fmt, content) in outputs.items():
            with (folder / name).open("xb") as stream:
                stream.write(content)
            files.append({"name": name, "format": fmt, "bytes": len(content),
                          "sha256": hashlib.sha256(content).hexdigest()})
        return {"window": win, "px_per_mm": px_per_mm, "width_px": width_px, "height_px": height_px,
                "fills": filters["fills"],
                "filters": {k: filters[k] for k in ("layers", "nets", "exclude_nets", "refs", "kinds")},
                "counts": counts, "highlighted": highlighted, "highlight": marked, "overlay": overlay_data,
                "files": files}
    return execute(VERSION, __file__, parameters, budgets, compute)
