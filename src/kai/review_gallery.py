"""kai review gallery: one self-contained offline HTML page of a board (a view, never evidence).

    kai review gallery <run> [--board SELECTOR] [--base SELECTOR|none] [--fills saved|refilled] [--timeout S]
    kai review gallery-index <run> GALLERY [GALLERY ...]

Copper, courtyards and the board outline are pcb_render's pictures of KiCad's own geometry (pcb_snapshot).
Silkscreen, mask, paste and fabrication layers are KiCad plots on its page frame, whose origin is the board
frame's; each side's Edge.Cuts plot must lie on the outline KiCad reports, or the page is refused. Every
coordinate in the page is therefore board mm. Marks go through pcb_render's highlight input: items changed
against the before board (pcb_diff's identity view), pad lands cut by the board edge or a foreign hole and rule
areas (board_findings). A changed outline or KiCad plot is named in the list and in unmarked_changes, not marked.
For the work board the saved findings of `kai evidence` are marked too, each source only while it is current; a source
that is not is named by its state. Missing 3D models come from the resolver of `kai pcb assembly`, without its paths.

All or nothing: unsupported, incomplete, failed or changed input leaves no page, only the manifest with its
errors and complete=false. The page and gallery.json are new files in a new scratch/review/<id>/ folder. The page
loads nothing: its policy admits only its own style and script, by hash. Board text is escaped or data.

The index links finished galleries, also of other runs, which it only reads. It is written like a gallery, under
scratch/review/ and the lock of the run named first; its links are relative and hold while the runs stay in place.
"""
from __future__ import annotations

import base64
from collections import Counter
import hashlib
from html import escape
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import quote
import xml.etree.ElementTree as ET

import shapely
from shapely.errors import GEOSException
from shapely.geometry import Point

from . import core, run as run_module
from .pcb_contract import ContractError
from .run import Run

SCHEMA = "kai.review-gallery/1"
INDEX_SCHEMA = "kai.review-gallery-index/1"
NOTICE = ("View only, not evidence: this page never replaces DRC, the gate, the final verdict or a release. "
          "It contains the artwork; share it only by the owner's decision.")
TEMPLATE = Path(__file__).with_name("review_gallery.html")
MAX_PAGE_BYTES = 40 * 2**20
FRAME_TOL_MM = 0.05  # plotted Edge.Cuts points against KiCad's outline
MARGIN_MM = 1.0
TOLERANCE_MM = 0.005  # chords of arcs and slots
FILLS = {"saved": "saved", "refilled": "refill"}  # fill state read -> extraction mode
# KiCad plots drawn over the copper: canonical layer -> (side, colour, opacity, shown at first)
ARTWORK = {"B.Mask": ("B", "#02ffee", 0.35, False), "B.Paste": ("B", "#00c2c2", 0.8, False),
           "B.Fab": ("B", "#8a90c0", 1, False), "B.SilkS": ("B", "#e8b2a7", 1, True),
           "F.Mask": ("F", "#d864ff", 0.35, False), "F.Paste": ("F", "#b4a09a", 0.8, False),
           "F.Fab": ("F", "#afafaf", 1, False), "F.SilkS": ("F", "#f2eda1", 1, True)}
# The first group lies under the others with a wider line, so that both marks of one item show.
MARKS = (("finding", "Strict DRC and analyzer findings", "#00e5ff", True),
         ("changed", "Added or changed (after)", "#40ff40", True),
         ("before", "Removed or changed (before)", "#ff5050", True),
         ("fill", "Only fill or flash changed", "#58a6ff", False), ("land", "Cut pad lands", "#ffb000", True),
         ("area", "Rule areas", "#ff66ff", False))
# Findings of `kai evidence` with a place on the board: kind -> (row of its source, name on the page)
SAVED = {"drc_item": ("drc_strict", "Strict DRC"), "advisory": ("advisory", "Analyzer"),
         "cut_land": ("lands", "Cut land labels")}
POINT_MM = 0.3  # radius of a mark at a saved position
MODEL_STATES = {"no_model": "no 3D model", "hidden": "every 3D model is hidden", "unresolved": "3D model not found",
                "unreadable": "3D model file unreadable", "unchecked": "3D model not checked"}
PAGE_FRAME = "translate(0 0) scale(1 1)"
SVG = "{http://www.w3.org/2000/svg}"
_ATTRIBUTES = {"path": {"d"}, "circle": {"cx", "cy", "r"}}
_PAINT = {"fill", "fill-rule", "fill-opacity", "stroke", "stroke-width", "stroke-opacity", "stroke-linecap",
          "stroke-linejoin", "stroke-dasharray"}


def add_parser(commands):
    from .pcb import _timeout
    p = commands.add_parser("gallery", help="write a self-contained offline HTML view of a board under scratch/review/")
    p.add_argument("run")
    p.add_argument("--board", default="work", help="work (default), original, edit:LABEL, candidate:ID or scratch:PATH")
    p.add_argument("--base", help="before board, a selector or none (default: original for work, work for edit: and "
                                  "candidate:, else none)")
    p.add_argument("--fills", choices=tuple(FILLS), default="saved", help="zone fills shown (default: as saved)")
    _timeout(p, 600)
    p.set_defaults(fn=cmd_gallery)
    p = commands.add_parser("gallery-index", help="write a page under scratch/review/ that links finished galleries "
                                                  "with their board hash, gate and final state")
    p.add_argument("run", help="run that receives the page; the galleries may belong to other runs")
    p.add_argument("galleries", nargs="+", metavar="GALLERY",
                   help="a gallery's folder or gallery.json, absolute, or relative to here or to the runs folder")
    p.set_defaults(fn=cmd_index)


# ------------------------------------------------------------------ pictures

def _short(value):
    """Coordinates with at most 4 decimals (0.1 um), like KiCad's own plots."""
    return re.sub(r"-?\d+\.\d{5,}", lambda m: f"{float(m[0]):.4f}".rstrip("0").rstrip("."), value)


def _element(tag, attributes, title=None):
    text = "".join(f' {k}="{escape(_short(str(v)))}"' for k, v in attributes.items())
    return f"<{tag}{text}>" + ("" if title is None else f"<title>{escape(title)}</title>") + f"</{tag}>"


def _style(text):
    return {k.strip(): v.strip() for k, _, v in (part.partition(":") for part in text.split(";")) if k.strip()}


def _artwork(data: bytes, colour: str):
    """(page elements in `colour`, points drawn) of a black-and-white KiCad SVG plot on its page frame. Text comes
    as strokes; the invisible search text and descriptions are dropped. Anything unknown is refused."""
    root = ET.fromstring(data)
    box = [float(v) for v in root.get("viewBox", "").split()]
    if root.tag != SVG + "svg" or len(box) != 4 or box[:2] != [0, 0]:
        raise ValueError("KiCad plot: expected an SVG page with its origin at 0,0")
    out, points = [], []

    def walk(node, paint, lettering, moved):
        for item in node:
            tag = item.tag.removeprefix(SVG) if isinstance(item.tag, str) else None
            if tag in ("title", "desc", "text"):
                continue
            turned = moved or item.get("transform", PAGE_FRAME) != PAGE_FRAME  # KiCad turns only its search text
            if tag not in ("g", *_ATTRIBUTES) or (tag != "g" and turned):
                raise ValueError(f"KiCad plot: unsupported {'transformed ' if turned else ''}element {tag!r}")
            style = paint | _style(item.get("style", ""))
            if tag == "g":
                walk(item, style, lettering or item.get("class") == "stroked-text", turned)
                continue
            for key in ("fill", "stroke"):
                if style.get(key, "none") not in ("none", "#000000"):
                    raise ValueError(f"KiCad plot: unexpected {key} {style[key]!r}")
            shape = {k: " ".join(item.get(k, "").split()) for k in _ATTRIBUTES[tag]}
            look = {"fill": "none" if style.get("fill", "none") == "none" else colour}
            if look["fill"] != "none" and "fill-rule" in style:
                look["fill-rule"] = style["fill-rule"]
            if style.get("stroke", "none") != "none":
                look.update({"stroke": colour, "stroke-linecap": "round", "stroke-linejoin": "round",
                             "stroke-width": float(style["stroke-width"])})
                if "stroke-dasharray" in style:
                    look["stroke-dasharray"] = " ".join(
                        str(float(v)) for v in style["stroke-dasharray"].replace(",", " ").split())
            if not lettering:
                if tag == "circle":
                    points.append((float(shape["cx"]) + float(shape["r"]), float(shape["cy"])))
                else:
                    points.extend((float(x), float(y)) for x, y in
                                  re.findall(r"M\s*(-?[\d.]+)[\s,]+(-?[\d.]+)", shape["d"]))
            if tag == "path" and look["fill"] == "none" and out and out[-1][0] == "path" and out[-1][2] == look:
                out[-1][1].append(shape)  # strokes of one pen: one element
            else:
                out.append((tag, [shape], look))
    walk(root, {}, False, False)
    return [_element(tag, look | shapes[0] | ({"d": " ".join(s["d"] for s in shapes)} if tag == "path" else {}))
            for tag, shapes, look in out], points


def _plot(run, board: Path, folder: Path, geometry, timeout) -> dict:
    """{layer: page elements} of the board's artwork layers, plotted by KiCad and tied to its outline."""
    from .pcb_query import polygons
    from .review_images import layer_aliases
    present = set().union(*layer_aliases(board).values())
    out = {}
    for layer in ("Edge.Cuts", *ARTWORK):
        if layer not in present:
            continue
        svg = core.fresh_output(folder / f"plot-{layer}.svg", run.path)
        rc, _, err, _ = core.run_cmd(
            [core.KICAD_CLI, "pcb", "export", "svg", "--mode-single", "--page-size-mode", "1",
             "--exclude-drawing-sheet", "--black-and-white", "--drill-shape-opt", "0", "--layers", layer,
             "--output", svg, board], cwd=board.parent, timeout=timeout)
        if rc or not svg.is_file():
            raise ValueError(f"KiCad plot of {layer} failed (rc={rc}): {err.strip()[:400]}")
        out[layer], points = _artwork(svg.read_bytes(), ARTWORK.get(layer, (None, "none"))[1])
        if layer == "Edge.Cuts":
            edge = shapely.union_all(polygons(geometry["outline"])).boundary
            off = max((edge.distance(Point(p)) for p in points), default=math.inf)
            if off > FRAME_TOL_MM:
                raise ValueError(f"KiCad's plot and board outline disagree by {off:.3f} mm; the artwork layers cannot "
                                 "be placed")
    if "Edge.Cuts" not in out:
        raise ValueError("the board has no Edge.Cuts layer")
    del out["Edge.Cuts"]
    return out


def _pictures(rendered: bytes, labels, nets, marks) -> tuple[dict, dict]:
    """({picture: elements}, {mark: elements}) of a pcb_render SVG. `labels` and `nets` are by lower-case UUID,
    `marks` maps a UUID to its mark names."""
    pictures, marked = {}, {name: [] for name, *_ in MARKS}
    for group in ET.fromstring(rendered).iter(SVG + "g"):
        name, base = group.get("id"), {k: v for k, v in group.attrib.items() if k != "id"}
        if set(base) - _PAINT:
            raise ValueError(f"unexpected picture group {name!r}")
        elements = pictures.setdefault(name, [])
        for item in group:
            tag = item.tag.removeprefix(SVG)
            if tag not in _ATTRIBUTES or set(item.attrib) - _ATTRIBUTES[tag] - _PAINT:
                raise ValueError(f"unexpected picture element {tag!r}")
            words = (item.findtext(SVG + "title") or "").split()
            if name == "highlight items":
                uid = words[2].lower()
                shape = {k: v for k, v in item.attrib.items() if k in _ATTRIBUTES[tag]}
                for mark in marks[uid]:
                    marked[mark].append(_element(tag, shape, labels[uid]))
                continue
            uid = words[1].lower() if name != "outline" else None
            attributes = dict(item.attrib)
            if nets.get(uid) is not None:
                attributes["data-n"] = nets[uid]
            elements.append(_element(tag, attributes, labels[uid] if uid else "board outline"))
    pictures.pop("highlight items", None)
    return pictures, marked


def _hole(drill, title=None) -> str:
    from .pcb_query import drill_shape
    if drill["shape"] == "circle":
        return _element("circle", {"cx": drill["pos"][0], "cy": drill["pos"][1], "r": drill["size"][0] / 2}, title)
    ring = drill_shape(drill, TOLERANCE_MM).exterior.coords
    return _element("path", {"d": "M " + " L ".join(f"{x:.4f} {y:.4f}" for x, y in ring) + " Z"}, title)


def _holes(geometry) -> list[str]:
    return ([_element("circle", {"cx": v["pos"][0], "cy": v["pos"][1], "r": v["drill"] / 2})
             for v in geometry["vias"]] + [_hole(p["drill"]) for p in geometry["pads"] if p["drill"]])


# ------------------------------------------------------------------ items

def _box(kind, item) -> list | None:
    """Bounds of an item in board mm, with a footprint's anchor and a pad's hole. An item without shape is its
    anchor, or None when it has none (a copper text without strokes)."""
    from .pcb_query import Budgets, centreline, drill_shape
    if kind == "tracks":
        x0, y0, x1, y1 = centreline(item, TOLERANCE_MM, Budgets()).bounds
        r = item["width"] / 2
        return [x0 - r, y0 - r, x1 + r, y1 + r]
    if kind == "vias":
        (x, y), r = item["pos"], item["diameter"] / 2
        return [x - r, y - r, x + r, y + r]
    if kind == "zones":
        polygons = item["outline"]
    elif kind == "copper_graphics":
        polygons = item["polygons"]
    else:
        polygons = [p for rings in item["courtyards" if kind == "footprints" else "copper"].values() for p in rings]
    points = [p for polygon in polygons for p in polygon["outer"]] + ([item["pos"]] if "pos" in item else [])
    if item.get("drill"):
        points += drill_shape(item["drill"], TOLERANCE_MM).exterior.coords
    if not points:
        return None
    xs, ys = zip(*points)
    return [min(xs), min(ys), max(xs), max(ys)]


def _union(boxes) -> list:
    x0, y0, x1, y1 = zip(*(b for b in boxes if b))
    return [min(x0), min(y0), max(x1), max(y1)]


def _items(geometry, facts) -> dict:
    """{lower-case UUID: {kind, item, label, net (name or None), box}}"""
    from .pcb_query import KINDS
    values = {f["id"].lower(): f["value"] for f in facts["footprints"]}
    refs = {f["id"].lower(): f["ref"] for f in geometry["footprints"]}
    out = {}
    for kind in KINDS:
        for item in geometry.get(kind, []):
            net = item.get("net")
            owner = refs.get((item.get("footprint") or "").lower())
            if kind == "footprints":
                label = f"{item['ref']} {values[item['id'].lower()]}".rstrip()
            elif kind in ("pads", "non_copper_pads"):
                label = f"pad {owner}.{item['number'] or '(unnumbered)'}"
            elif kind == "tracks":
                label = f"track {item['width']:g} mm {item['layer']}"
            elif kind == "vias":
                label = f"via {item['diameter']:g}/{item['drill']:g} mm"
            elif kind == "zones":
                label = ("rule area " if item["rule_area"] else "zone ") + (item.get("name") or "")
            else:
                label = f"copper graphic {item['layer']}"
            if kind != "pads" and kind != "non_copper_pads" and owner:
                label = f"{label.rstrip()} of {owner}"
            if net:
                label += f" [{net}]"
            out[item["id"].lower()] = {"kind": kind, "item": item, "label": label, "net": net or None,
                                       "box": _box(kind, item)}
    return out


def _findings(after, before, changes) -> tuple[list, dict]:
    """(page rows, {side: {UUID: mark names}})"""
    from .board_findings import area_summary, board_changes, cut_lands, land_text, rule_areas
    rows, marks = [], {"after": {}, "before": {}}

    def add(mark, uid, side, text):
        uid = uid.lower()
        entry = (after if side == "after" else before)["items"].get(uid)
        if entry is None:
            raise ValueError(f"{mark}: item {uid} is not in KiCad's geometry of the {side} board")
        marks[side].setdefault(uid, set()).add(mark)
        rows.append({"mark": mark, "text": text or entry["label"], "side": side, "box": entry["box"], "id": uid})

    board = board_changes(before["facts"], after["facts"]) if before else None
    news = {(e["id"], e["layer"]): word + e["text"]
            for key, word in (("new", "Newly cut: "), ("worse", "Cut changed: "))
            for e in board["lands"][key]} if board else {}
    lands = cut_lands(after["facts"])
    for land in lands["numbered"] + lands["unnumbered"]:
        add("land", land["id"], "after",
            news.get((land["id"], land["layer"])) or "Cut land: " + land_text(land))
        rows[-1]["layer"] = land["layer"]
    if lands["off_board"]:
        rows.append({"mark": "land", "text": f"{len(lands['off_board'])} pad lands lie wholly off the board",
                     "side": "after", "id": None,
                     "box": _union(after["items"][land["id"].lower()]["box"] for land in lands["off_board"])})
    for entry in board["rule_areas"]["relaxed"] if board else ():
        add("area", entry["id"], "before", "Relaxed: " + entry["text"])
    for area in rule_areas(after["facts"]):
        add("area", area["id"], "after", "Rule area: " + area_summary(area))
    for change in changes:
        entry, cls = change["entry"], change["class"]
        items = (before if cls == "removed" else after)["items"]
        label = items[entry["id"].lower()]["label"]
        text = f"{cls.replace('_', ' ').capitalize()} {label}" + (
            f": {', '.join(entry['aspects'])}" if "aspects" in entry else "")
        mark = {"removed": "before", "fill_only": "fill"}.get(cls, "changed")
        add(mark, entry["id"], "before" if cls == "removed" else "after", text)
        if cls == "modified":
            marks["before"].setdefault(entry["id"].lower(), set()).add("before")
    return rows, marks


def _points(value) -> list:
    """The board positions in a finding's saved value: {"x", "y"} or [x, y], also nested in lists."""
    if isinstance(value, dict):
        value = [value.get("x"), value.get("y")]
    if not isinstance(value, (list, tuple)):
        return []
    if len(value) == 2 and all(type(v) in (int, float) and math.isfinite(v) for v in value):
        return [tuple(value)]
    return [p for v in value for p in _points(v)]


def _saved_findings(run, items, rows, marks) -> tuple[list, list, dict]:
    """(page rows, marks at saved positions, {source: {"state", "shown"}}) of `kai evidence` for the work board. The
    violations excluded in KiCad are counted beside the strict DRC ("excluded"): they are not among its findings. So are
    the analyzer's info entries nobody judged ("info_not_shown").

    An item the page can draw by UUID is marked in `marks`, any other at its saved position; a finding with neither is
    only listed. A cut land that `rows` already lists gains its label state there."""
    from .evidence import _quiet, observe
    seen = observe(run)
    states = {source: seen["consistency"] if seen["consistency"] != "stable"
              else "unreadable" if "items" in seen["rows"] else seen["rows"][source]["state"]
              for source, _ in SAVED.values()}
    labels = seen["rows"]["dispositions"]["state"] == "current"
    found = {f["id"]: f for f in seen["found"]}
    lands = {(r["id"], r["layer"]): r for r in rows if "layer" in r}
    out, points, shown, info = [], [], Counter(), 0
    for item in seen["items"]:
        finding = found.get(item["id"])
        if finding is None or finding["kind"] not in SAVED or finding["inputs"].get("label") == "contradicted":
            continue
        kind, subject, inputs = finding["kind"], finding["subject"], finding["inputs"]
        source, name = SAVED[kind]
        if states[source] not in ("current", "incomplete"):
            continue
        if _quiet(item):  # as in `kai evidence --items`: counted, not listed
            info += 1
            continue
        shown[source] += 1
        label = item["state"] if labels else "label unreadable"
        if kind == "cut_land" and (row := lands.get((subject["pad"].lower(), subject["layer"]))):
            row["text"] += f" ({label})"
            continue
        uids = [u.lower() for u in item.get("objects") or subject.get("items") or subject.get("objects")
                or [subject.get("pad")] if u]
        known = [u for u in uids if u in items and items[u]["box"]]
        for uid in known:
            marks.setdefault(uid, set()).add("finding")
        saved = inputs.get("positions") or []
        places = _points([p for u, p in saved if (u or "").lower() not in known])
        if not known and not places:
            places = _points(item.get("position"))
        text = f"{name.removesuffix(' labels')}, {label}: {item['text']}"
        points += [_element("circle", {"cx": x, "cy": y, "r": POINT_MM}, text) for x, y in places]
        # The smallest item is the most telling view: the other one is often a whole zone.
        boxes = ([items[u]["box"] for u in known]
                 or [[x - POINT_MM, y - POINT_MM, x + POINT_MM, y + POINT_MM] for x, y in places])
        box = min(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), default=None)
        out.append({"mark": "finding", "text": text + ("" if box else " (no position known)"), "side": "after",
                    "box": box, "id": known[0] if known else None})
    saved = {s: {"state": state, "shown": shown[s]} for s, state in states.items()}
    if saved["drc_strict"]["state"] in ("current", "incomplete") and (n := seen["rows"]["drc_strict"].get("excluded")):
        saved["drc_strict"]["excluded"] = n
    if info:
        saved["advisory"]["info_not_shown"] = info
    return out, points, saved


def _models(run, selector, copy: Path, geometry, timeout) -> dict:
    """{"state": "checked", "not_fitted", "rows": [{"id", "state"}]} of the fitted footprints without a usable 3D
    model, or {"state": "not_checked", "reason"}."""
    from . import pcb_assembly, pcb_io
    from .pcb_query import BudgetExceeded, Budgets, Clock
    try:
        forms = pcb_assembly._board_file(copy)[0]
        if set(forms) != {fp["id"].lower() for fp in geometry["footprints"]}:
            raise ContractError("/board", "its footprints are not those KiCad reads")
        fitted = [fp for fp in geometry["footprints"] if not forms[fp["id"].lower()]["dnp"]]
        resolvers = pcb_assembly._resolvers(run, selector, pcb_io.resolve_board(run, selector))
        rows = pcb_assembly._models(fitted, forms, resolvers,
                                    Clock(time.perf_counter(), Budgets(timeout_s=timeout)))
    except (BudgetExceeded, ValueError, OSError, KeyError, AttributeError) as exc:
        return {"state": "not_checked",  # an OSError would name a local path
                "reason": getattr(exc, "reason", None) if isinstance(exc, ContractError) else type(exc).__name__}
    return {"state": "checked", "not_fitted": len(forms) - len(fitted),
            "rows": [{"id": r["id"].lower(), "state": r["state"]} for r in rows if r["state"] != "ok"]}


# ------------------------------------------------------------------ build

def _data(result):
    """The data of an ok P1 result; any other completeness is refused with its reason."""
    if not result["ok"]:
        error = (result["errors"] or [{"path": "", "reason": "; ".join(result["warnings"]) or "not ok"}])[0]
        raise ContractError(error["path"], f"{result['schema_version']} {result['completeness']}: {error['reason']}")
    return result["data"]


def _load(run, name, selector, a, folders) -> dict:
    """KiCad's geometry, facts and artwork of one board, all read from the snapshot's private copy."""
    from .board import board_facts
    from .pcb_snapshot import snapshot
    print(f"kai review gallery: reading {selector} from KiCad", file=sys.stderr)
    snap = snapshot(run, selector, fills=FILLS[a.fills], label=f"gallery-{name}", timeout=a.timeout)
    folders.append(snap.output_dir)
    geometry = _data(snap.result)
    copy, = (snap.output_dir / "input").glob("*.kicad_pcb")
    try:
        facts = board_facts(copy, snap.output_dir / "facts.json")
    except SystemExit:
        raise ValueError(f"KiCad could not read the facts of {selector} (see stderr)") from None
    return {"selector": selector, "file": copy.name, "geometry": geometry, "facts": facts,
            "hashes": geometry["provenance"]["input_hashes"], "folder": snap.output_dir,
            "items": _items(geometry, facts), "art": _plot(run, copy, snap.output_dir, geometry, a.timeout),
            "models": _models(run, selector, copy, geometry, a.timeout)}


def _check_current(run, sides):
    from . import pcb_io
    for side in sides.values():
        pcb_io.resolve_board(run, side["selector"], expected_hashes=side["hashes"])


def _base(run, a) -> tuple[str | None, str | None]:
    """(before selector, why there is none)"""
    from . import pcb_io
    kind = a.board.partition(":")[0]
    base = a.base or {"work": "original", "edit": "work", "candidate": "work"}.get(kind, "none")
    if base == "none":
        return None, "no before board was asked for"
    if (pcb_io.input_hashes(run, pcb_io.resolve_board(run, base))
            == pcb_io.input_hashes(run, pcb_io.resolve_board(run, a.board))):
        return None, f"{base} has the same board, project and rules files"
    return base, None


def _json(value) -> str:
    """JSON that no HTML parser can leave: <, > and & only as escapes."""
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return re.sub("[<>&\u2028\u2029]", lambda m: f"\\u{ord(m[0]):04x}", text)


def _nets(sides) -> tuple[list, dict]:
    """(page net table with each board's own numbers, {name: index}) shared by both boards."""
    from .pcb_diff import track_length
    names = sorted({e["net"] for s in sides.values() for e in s["items"].values() if e["net"]})
    table = {n: {"text": {}, "box": {}} for n in names}
    for name, side in sides.items():
        groups = {}
        for entry in side["items"].values():
            if entry["net"] and entry["box"]:
                groups.setdefault(entry["net"], []).append(entry)
        for net, entries in groups.items():
            table[net]["box"][name] = [round(v, 4) for v in _union(e["box"] for e in entries)]
            count = Counter(e["kind"] for e in entries)
            length = sum(track_length(e["item"]) for e in entries if e["kind"] == "tracks")
            table[net]["text"][name] = f"{net}: {count['pads']} pads, {count['vias']} vias, {length:.2f} mm of track"
    return list(table.values()), {n: i for i, n in enumerate(names)}


def _render(side, window, marks, index, a):
    from .pcb_query import Budgets
    from .pcb_render import render
    folder = side["folder"] / "render"
    folder.mkdir()
    data = _data(render(side["geometry"], fills=a.fills, px_per_mm=20, out_dir=folder, formats=("svg",), window=window,
                        highlight={"ids": sorted(marks)}, max_side=2**31, max_pixels=2**62,
                        budgets=Budgets(timeout_s=a.timeout)))
    pictures, marked = _pictures(
        (folder / "render.svg").read_bytes(), {uid: f"{e['label']} {uid}" for uid, e in side["items"].items()},
        {uid: index[e["net"]] for uid, e in side["items"].items() if e["net"]}, marks)
    not_drawn = []
    for uid in data["highlight"]["not_drawn"]:
        entry = side["items"][uid]
        if entry["item"].get("drill") and entry["kind"] == "pads":  # a hole without copper
            for mark in marks[uid]:
                marked[mark].append(_hole(entry["item"]["drill"], f"{entry['label']} {uid}"))
        else:
            not_drawn.append(uid)
    return pictures, marked, not_drawn


def _layers(copper) -> list[dict]:
    """The page's layer switches in drawing order; `key` is the picture or artwork layer behind each."""
    from .pcb_render import BACKGROUND, _colour
    out = [{"key": "copper " + l, "label": l, "colour": _colour(copper, l), "opacity": 1, "on": True,
            "side": "F" if l == copper[0] else "B" if l == copper[-1] else "I"} for l in reversed(copper)]
    out += [{"key": l, "label": l, "colour": colour, "opacity": opacity, "on": on, "side": s}
            for l, (s, colour, opacity, on) in ARTWORK.items()]
    return out + [{"key": key, "label": label, "colour": colour, "opacity": 1, "on": on, "side": None}
                  for key, label, colour, on in (("holes", "Holes", BACKGROUND, True),
                                                 ("zone outlines", "Zone and rule area outlines", "#8899aa", False),
                                                 ("footprints", "Courtyards", "#d0d0d0", False),
                                                 ("outline", "Board outline", "#e6e650", True))]


def _header(run, sides, note, saved, a) -> str:
    def line(label, side):
        return (f"<div>{label}: <strong>{escape(side['selector'])}</strong> {escape(side['file'])}, board SHA-256 "
                f"<code>{side['hashes']['board']}</code></div>")
    lines = [f"<h1>{escape(run.path.name)}</h1>", f'<p class="notice">{escape(NOTICE)}</p>',
             line("Board", sides["after"]),
             line("Before", sides["before"]) if "before" in sides else f"<div>Before: none ({escape(note)})</div>",
             f"<div>KiCad {escape(sides['after']['geometry']['provenance']['kicad_version'])}, zone fills "
             f"{'as saved in the file' if a.fills == 'saved' else 'refilled in a private copy'}. Coordinates are "
             "KiCad board mm.</div>",
             "<div>Saved findings (kai evidence): " + (" | ".join(
                 f"{name} " + (f"{s['shown']}{' (incomplete)' if s['state'] == 'incomplete' else ''}"
                               + (f", {s['excluded']} excluded in KiCad not shown" if "excluded" in s else "")
                               + (f", {s['info_not_shown']} info entries not shown" if "info_not_shown" in s else "")
                               if s["state"] in ("current", "incomplete")
                               else f"{escape(s['state'].replace('_', ' '))}, not shown")
                 for source, name in SAVED.values() for s in [saved[source]])
                 if saved else "shown for the work board only") + "</div>"]
    return "<header>" + "\n".join(lines) + "</header>"


def _sha(text) -> str:
    """A content policy's source expression for an inline block."""
    return f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'"


def _page(values) -> bytes:
    """The template with its @@NAME@@ fields filled in one pass; the policy names the page's own style and script."""
    template = TEMPLATE.read_text(encoding="utf-8")
    source = {tag: _sha(re.search(rf"<{tag}>(.*?)</{tag}>", template, re.S)[1]) for tag in ("style", "script")}
    values = values | {"CSP": f"default-src 'none'; style-src {source['style']}; script-src {source['script']}; "
                              "base-uri 'none'; form-action 'none'"}
    page = re.sub(r"@@([A-Z]+)@@", lambda m: values[m[1]], template).encode("utf-8")
    if len(page) > MAX_PAGE_BYTES:
        raise ValueError(f"the page would be {len(page)} bytes, more than {MAX_PAGE_BYTES}")
    return page


def build(run, a, folders) -> tuple[bytes, dict]:
    """(page, manifest fields) of a.board against its before board. Snapshot folders are added to `folders`."""
    from .pcb_diff import diff
    from .pcb_query import Budgets, polygons
    base, note = _base(run, a)
    sides = {"after": _load(run, "after", a.board, a, folders)}
    if base:
        sides["before"] = _load(run, "before", base, a, folders)
    after, before = sides["after"], sides.get("before")
    changes, unmarked = [], []
    if before:
        print("kai review gallery: comparing the boards", file=sys.stderr)
        compared = _data(diff(before["geometry"], after["geometry"], base_fills=a.fills, new_fills=a.fills,
                              budgets=Budgets(timeout_s=a.timeout)))
        identity = compared["identity"]
        # Copper drawn again under another UUID is no change to look at.
        changes = [{"class": cls, "entry": e} for cls in ("added", "removed", "modified", "fill_only")
                   for e in identity[cls] if e.get("geometry") != "reidentified"]
        unmarked = (["Edge.Cuts"] if compared["board"]["outline"] == "changed" else []) + [
            l for l in ARTWORK if before["art"].get(l, []) != after["art"].get(l, [])]
    rows, marks = _findings(after, before, changes)
    found, points, saved = (_saved_findings(run, after["items"], rows, marks["after"]) if a.board == "work"
                            else ([], [], None))
    board = {n: list(shapely.union_all(polygons(s["geometry"]["outline"])).bounds) for n, s in sides.items()}
    x0, y0, x1, y1 = _union([*board.values(), *(e["box"] for s in sides.values() for e in s["items"].values())])
    window = [x0 - MARGIN_MM, y0 - MARGIN_MM, x1 + MARGIN_MM, y1 + MARGIN_MM]
    nets, index = _nets(sides)
    copper = after["geometry"]["layers"]
    if before and before["geometry"]["layers"] != copper:
        raise ValueError("the boards have different copper layers; give --base none")
    rows = [{"mark": "changed", "text": f"{layer} differs from the before board (not marked item by item)",
             "side": "after", "box": None, "id": None} for layer in unmarked] + found + rows
    layers, drawings, marked, not_drawn = _layers(copper), [], {name: [] for name, *_ in MARKS}, {}
    layers = [l for l in layers if l["key"] not in ARTWORK or any(l["key"] in s["art"] for s in sides.values())]
    for name, side in sides.items():
        print(f"kai review gallery: drawing {side['selector']}", file=sys.stderr)
        pictures, drawn, not_drawn[name] = _render(side, window, marks[name], index, a)
        pictures.update(side["art"], holes=_holes(side["geometry"]))
        groups = []
        for i, layer in enumerate(layers):
            colour = layer["colour"]
            paint = {"data-l": i, "class": "" if layer["on"] else "hidden", "opacity": layer["opacity"]}
            if layer["key"] == "holes":
                paint |= {"fill": colour, "stroke": "#8899aa", "stroke-width": 0.03}
            elif layer["key"].startswith("copper "):
                paint |= {"fill": colour, "fill-opacity": 0.8, "stroke-opacity": 0.8}
            groups.append(_group(paint, pictures.get(layer["key"], [])))
        drawings.append(_group({"data-side": name, "class": "" if name == "after" else "hidden"}, groups))
        for mark, elements in drawn.items():
            marked[mark] += elements
    marked["finding"] += points
    overlays = [_group({"data-m": i, "class": "mark" + ("" if on else " hidden"), "fill": "none", "stroke": colour},
                       marked[name]) for i, (name, _, colour, on) in enumerate(MARKS)]
    # The page opens on the board, also without JavaScript.
    bx0, by0, bx1, by1 = board["after"]
    view = " ".join(f"{v:.4f}" for v in (bx0 - 1, by0 - 1, bx1 - bx0 + 2, by1 - by0 + 2))
    svg = (f'<svg id="board" xmlns="http://www.w3.org/2000/svg" viewBox="{view}" role="img" aria-label="Board">\n'
           '<g id="flip">\n' + "\n".join(drawings + overlays) + '\n<g id="pick"></g>\n</g>\n</svg>')

    def rounded(box):
        return [round(v, 4) for v in box]

    def ordered(rows):
        return sorted(rows, key=lambda r: [int(t) if t.isdecimal() else t.casefold()
                                           for t in re.split(r"([0-9]+)", r["text"])])

    def modelled(side, name):
        """Rows of the footprints without a usable 3D model; what was not checked is a row of its own."""
        models, box = side["models"], rounded(board[name])
        if models["state"] != "checked":
            return [{"text": f"3D models were not checked: {models['reason']}", "box": box, "id": None}]
        rows = ordered({"text": f"{e['label']}  {e['item']['side']}  {MODEL_STATES[r['state']]}",
                        "box": rounded(e["box"]), "id": r["id"]}
                       for r in models["rows"] for e in [side["items"][r["id"]]])
        return rows + ([{"text": f"{n} footprints marked do not populate: 3D models not checked", "box": box,
                         "id": None}] if (n := models["not_fitted"]) else [])

    def listed(side, kind):
        def where(entry):
            item = entry["item"]
            place = f"{item['side']} " if kind == "footprints" else ""
            return f"{entry['label']}  {place}x {item['pos'][0]:g} y {item['pos'][1]:g}"
        return ordered({"text": where(e), "box": rounded(e["box"]), "id": uid} for uid, e in side["items"].items()
                       if e["kind"] == kind)
    counts = Counter(mark for names in marks.values() for item in names.values() for mark in item)
    counts["finding"] = len(found)

    def mark_label(name, label):
        if name == "finding" and saved is None:
            return f"{label}: not shown"
        partly = name == "finding" and any(saved[s]["state"] != "current" for s in ("drc_strict", "advisory"))
        return f"{label}: {counts[name]}" + (" (not complete, see the page header)" if partly else "")
    data = {"board_box": rounded(board["after"]), "nets": nets,
            "layers": [{k: l[k] for k in ("label", "colour", "on", "side")} for l in layers],
            "marks": [{"label": mark_label(name, label), "colour": colour, "on": on}
                      for name, label, colour, on in MARKS],
            "findings": [dict(r, box=rounded(r["box"] or board["after"])) for r in rows],
            "sides": {n: {"label": f"{n.capitalize()}: {s['selector']}", "components": listed(s, "footprints"),
                          "pads": listed(s, "pads"), "models": modelled(s, n)} for n, s in sides.items()}}
    page = _page({"TITLE": escape(f"{run.path.name} {a.board} view"), "HEADER": _header(run, sides, note, saved, a),
                  "SVG": svg, "DATA": _json(data)})
    _check_current(run, sides)
    return page, {
        "sides": {n: {"selector": s["selector"], "file": s["file"], "input_hashes": s["hashes"],
                      "outline_box_mm": board[n], "items": dict(Counter(e["kind"] for e in s["items"].values())),
                      "marked_not_drawn": not_drawn[n],
                      "models": {k: v for k, v in s["models"].items() if k != "rows"} | (
                          {"without_model": dict(Counter(r["state"] for r in s["models"]["rows"]))}
                          if "rows" in s["models"] else {})} for n, s in sides.items()},
        "no_before": note, "kicad_version": after["geometry"]["provenance"]["kicad_version"],
        "layers": [l["key"] for l in layers], "marks": {name: counts[name] for name, *_ in MARKS},
        "unmarked_changes": unmarked, "saved_findings": saved}


def _group(attributes, elements) -> str:
    opened = _element("g", {k: v for k, v in attributes.items() if v != ""}).removesuffix("</g>")
    return "\n".join([opened, *elements, "</g>"])


def cmd_gallery(a):
    from .dispatch import validate_run_kind
    from .review_images import _artifact
    run = Run.resolve(a.run)
    validate_run_kind(run, "project", "kai review gallery", use_die=True)
    root = run.path / "scratch" / "review" / secrets.token_hex(16)
    if not core.inside_unlinked(root, run.path):
        core.die("unsafe review output folder")
    root.mkdir(parents=True)
    folders, page = [], None
    manifest = {"schema": SCHEMA, "diagnostic_only": True, "notice": NOTICE, "complete": False,
                "options": {"board": a.board, "base": a.base, "fills": a.fills, "timeout": a.timeout},
                "page": None, "errors": []}
    try:
        page, fields = build(run, a, folders)
        manifest.update(fields)
        path = core.fresh_output(root / "gallery.html", run.path)
        core.write_bytes(path, page)
        manifest.update(page=_artifact(run, path), complete=True)
    except (OSError, ValueError, KeyError, ET.ParseError, GEOSException) as exc:
        manifest["errors"].append(f"{type(exc).__name__}: {exc}" if isinstance(exc, KeyError) else str(exc))
    finally:
        for folder in folders:
            core.remove_tree(folder, run.path)
    path = core.fresh_output(root / "gallery.json", run.path)
    core.write_json(path, manifest)
    result = {"schema": SCHEMA, **{k: manifest[k] for k in ("complete", "diagnostic_only", "page", "errors")},
              "manifest": _artifact(run, path), "marks": manifest.get("marks"),
              "unmarked_changes": manifest.get("unmarked_changes"), "saved_findings": manifest.get("saved_findings"),
              "models": manifest["sides"]["after"]["models"] if page else None,
              "board_sha256": manifest["sides"]["after"]["input_hashes"]["board"] if page else None}
    run.journal("review-gallery", **result)
    core.print_json(result)
    return 0 if manifest["complete"] else 1


# ------------------------------------------------------------------ index of several galleries

INDEX_NOTICE = ("View only, not evidence: this page never replaces DRC, the gate, the final verdict or a release. "
                "The linked pages contain the artwork; share them only by the owner's decision.")
INDEX_STYLE = """:root { color-scheme: dark; }
body { margin: 0; padding: .8rem; font: 13px/1.45 system-ui, sans-serif; background: #161b21; color: #dde3ea; }
h1 { font-size: 1rem; margin: 0; }
.notice { color: #ffcf6b; }
p { margin: .3rem 0; }
code { font: 11px/1.5 ui-monospace, Consolas, monospace; overflow-wrap: anywhere; }
table { border-collapse: collapse; margin-top: .8rem; }
th, td { text-align: left; vertical-align: top; padding: .3rem .8rem .3rem 0; border-bottom: 1px solid #333c47; }
th { color: #9aa7b5; }
a { color: #7ab8ff; }"""


def _finished(ref: str) -> tuple:
    """(run, its gallery.html, gallery.json content) of a finished gallery whose page is the one it records."""
    from . import pcb_io
    from .review_images import _artifact
    if hazard := core.path_hazard(ref):
        raise ValueError(hazard)
    folder = Path(os.path.abspath(ref))
    if not Path(ref).is_absolute() and not folder.exists():
        folder = Path(os.path.abspath(run_module.RUNS / ref))
    if folder.name == "gallery.json":
        folder = folder.parent
    if len(folder.parents) < 3 or [p.name for p in folder.parents[:2]] != ["review", "scratch"]:
        raise ValueError("expected a folder scratch/review/<id>/ of a run, or its gallery.json")
    run = Run(folder.parents[2])
    folder = run.path / "scratch" / "review" / folder.name
    record = core.read_json(pcb_io._safe(run, folder / "gallery.json", required=True))
    if not isinstance(record, dict) or record.get("schema") != SCHEMA or record.get("complete") is not True:
        raise ValueError("not a finished gallery")
    if _artifact(run, folder / "gallery.html") != record.get("page"):
        raise ValueError("the page is not the one its gallery.json records; make the gallery again")
    return run, folder / "gallery.html", record


def _unit(run, page, record, seen) -> dict:
    """One row of the index: what the page shows, whether that is still so, and the run's gate and final now."""
    from . import pcb_io
    states = {}
    for name, side in record["sides"].items():
        try:
            pcb_io.resolve_board(run, side["selector"], expected_hashes=side["input_hashes"])
            states[name] = "current"
        except ContractError as exc:
            states[name] = "stale" if exc.path.startswith("/input_hashes") else "missing"
    if seen["consistency"] == "stable":
        final = seen["rows"]["final"]
        words = final["state"].replace("_", " ")
        gate, final = seen["rows"]["gate"]["status"], (
            str(final["verdict"]) if final["state"] == "current"
            else f"{words}: {final['verdict']}" if final.get("verdict") else words)
    else:
        gate = final = "unreadable" if seen["consistency"] == "unreadable" else "files changed while they were read"
    after = record["sides"]["after"]
    return {"run_id": run.path.name, "page": page.relative_to(run.path).as_posix(),
            "page_sha256": record["page"]["sha256"], "selector": after["selector"], "file": after["file"],
            "board_sha256": after["input_hashes"]["board"], "board_state": states["after"],
            "before_state": states.get("before"), "gate": gate, "final": final}


def _index(units, links, at) -> bytes:
    def cell(text, bad=False):
        return f"<td{' class="notice"' if bad else ''}>{text}</td>"
    rows = []
    for u, link in zip(units, links):
        board = u["board_state"] + (": board, project or rules file changed since the page was made"
                                    if u["board_state"] == "stale" else "")
        if u["before_state"] not in (None, "current"):
            board += f"; before board {u['before_state']}"
        rows.append("<tr>" + cell(f'<a href="{escape(link)}">{escape(u["run_id"])}</a>')
                    + cell(f"{escape(u['selector'])} {escape(u['file'])}<br><code>{escape(u['board_sha256'])}</code>")
                    + cell(escape(board), board != "current") + cell(escape(u["gate"]), u["gate"] != "PASS")
                    + cell(escape(u["final"]), u["final"] != "PASS") + "</tr>")
    policy = f"default-src 'none'; style-src {_sha(INDEX_STYLE)}; base-uri 'none'; form-action 'none'"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{policy}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Board galleries</title>
<style>{INDEX_STYLE}</style>
</head>
<body>
<h1>Board galleries</h1>
<p class="notice">{escape(INDEX_NOTICE)}</p>
<p>State at {escape(at)}. Gate and final belong to the run's work files at that time, also where a page shows another or
an earlier board. The links hold while the runs stay in the runs folder.</p>
<table>
<tr><th>Unit</th><th>Board on the page, SHA-256</th><th>Board now</th><th>Gate</th><th>Final</th></tr>
{chr(10).join(rows)}
</table>
</body>
</html>
""".encode("utf-8")


def cmd_index(a):
    from .evidence import observe
    from .review_images import _artifact
    galleries = {}
    for ref in a.galleries:
        try:
            run, page, record = _finished(ref)
            galleries[page] = run, page, record
        except (OSError, ValueError) as exc:
            core.die(f"kai review gallery-index: {ref}: {exc}")
    seen = {run.path: run for run, *_ in galleries.values()}
    seen = {path: observe(run) for path, run in seen.items()}
    try:
        units = [_unit(run, page, record, seen[run.path]) for run, page, record in galleries.values()]
    except (KeyError, TypeError, AttributeError) as exc:
        core.die(f"kai review gallery-index: malformed gallery.json: {type(exc).__name__}: {exc}")
    run, at = Run.resolve(a.run), core.now()  # last: it is the active run again
    root = run.path / "scratch" / "review" / secrets.token_hex(16)
    if not core.inside_unlinked(root, run.path):
        core.die("unsafe review output folder")
    root.mkdir(parents=True)
    links = [quote(Path(os.path.relpath(page, root)).as_posix()) for page in galleries]
    path = core.fresh_output(root / "index.html", run.path)
    core.write_bytes(path, _index(units, links, at))
    manifest = {"schema": INDEX_SCHEMA, "diagnostic_only": True, "notice": INDEX_NOTICE, "at": at,
                "page": _artifact(run, path), "units": units}
    path = core.fresh_output(root / "index.json", run.path)
    core.write_json(path, manifest)
    result = {k: manifest[k] for k in ("schema", "diagnostic_only", "page", "units")}
    result["manifest"] = _artifact(run, path)
    run.journal("review-gallery-index", page=result["page"], manifest=result["manifest"], units=len(units))
    core.print_json(result)
    return 0
