"""Registered PCB views for one measured alternative. No adoption or work changes."""
from __future__ import annotations

import hashlib
import json
import math
from xml.sax.saxutils import escape

from . import core, pcb_build, pcb_diff, pcb_io, pcb_query, pcb_render

SCHEMA = "kai.compare-overlay/1"
WIDTH, HEIGHT, TOP = 1440, 840, 92
FILLS = "refilled"
TONES = {"before": "#ff9980", "after": "#66ebaf", "removed": "#a6cfff", "added": "#ffd464"}
MAX_MARKS = 10_000


def _require(result, what):
    if not result["ok"]:
        raise ValueError(f"{what}: {result['completeness']} {result['errors'][:2]}")
    return result["data"]


def _locations(diffs, errors):
    """Use reported item positions only. UUID membership alone does not locate a violation."""
    marks = []
    missing = 0
    for mode, diff in diffs.items():
        if not diff or not diff.get("ok"):
            errors.append(f"{mode} DRC changes unavailable")
            continue
        for change, side in (("removed", "before"), ("added", "after")):
            for index, violation in enumerate(diff["data"][change]):
                for item in violation["items"] or [{}]:
                    pos = item.get("pos")
                    xy = [pos.get(c) for c in ("x", "y")] if isinstance(pos, dict) else [None]
                    if not all(type(v) in (int, float) and math.isfinite(v) for v in xy):
                        missing += 1
                        xy = None
                    marks.append({"side": side, "change": change, "mode": mode, "entry_index": index,
                                  "uuid": item.get("uuid"), "pos_mm": xy,
                                  **{k: violation[k] for k in ("type", "category", "severity", "status")}})
                    if len(marks) > MAX_MARKS:
                        raise ValueError("too many DRC markers for a registered view")
    if missing:
        errors.append(f"{missing} DRC item locations missing")
    return marks


def _bounds(kind, record, tolerance):
    """Include even copper outside the board and the full sweep of each edited arc."""
    if kind in pcb_diff.COPPER_KINDS:
        layers = pcb_query.record_copper(kind, record, tolerance, pcb_query.Budgets())
        for polygons in layers.values():
            for p in polygons:
                yield p.bounds
    for rings in (record.get("outline", []), *record.get("courtyards", {}).values()):
        for p in pcb_query.polygons(rings):
            yield p.bounds


def _changes(data, points):
    marks = []
    for change in ("added", "removed", "modified", "fill_only"):
        for entry in data["identity"][change]:
            for side in ("before", "after"):
                record = entry.get(side)
                if record is None:
                    continue
                kind = entry["kind"]
                for x0, y0, x1, y1 in _bounds(kind, record, data["tolerance"]):
                    points.extend(((x0, y0), (x1, y1)))
                if kind == "tracks":
                    pos = record.get("mid") or [(a + b) / 2 for a, b in zip(record["start"], record["end"])]
                elif "pos" in record:
                    pos = record["pos"]
                else:
                    # A real outline point, not a bounding box centre which can lie in a hole.
                    pos = (record.get("outline") or record.get("polygons"))[0]["outer"][0]
                points.append(pos)
                marks.append({"side": side, "change": change, "kind": kind, "uuid": record["id"],
                              "pos_mm": pos, "nets": entry["nets"], "aspects": entry.get("aspects", []),
                              "geometry": entry.get("geometry")})
                if len(marks) > MAX_MARKS:
                    raise ValueError("too many changed objects for a registered view")
    return marks


def _pair(geometry, pair):
    refs = {fp["id"].lower(): fp["ref"] for fp in geometry["footprints"]}
    hits = []
    for name in pair:
        matches = [p for p in geometry["pads"]
                   if f"{refs[p['footprint'].lower()]}.{p['number']}" == name]
        if len(matches) != 1:
            return None
        hits.append(matches[0])
    if hits[0]["id"] == hits[1]["id"]:
        return None
    return {"pads": [{"ref": name, "uuid": pad["id"], "pos_mm": pad["pos"]} for name, pad in zip(pair, hits)],
            "distance_mm": round(math.dist(hits[0]["pos"], hits[1]["pos"]), 6)}


def _frame(points):
    if not points:
        raise ValueError("no changed area or board outline to frame")
    xs, ys = zip(*points)
    dx, dy = max(xs) - min(xs), max(ys) - min(ys)
    ppm = min(WIDTH / max(8, dx * 1.25), HEIGHT / max(5, dy * 1.25))
    cx, cy = min(xs) + dx / 2, min(ys) + dy / 2
    window = [cx - WIDTH / (2 * ppm), cy - HEIGHT / (2 * ppm),
              cx + WIDTH / (2 * ppm), cy + HEIGHT / (2 * ppm)]
    return window, ppm


def _location_key(mark):
    return (mark["change"], mark["uuid"], mark["category"], mark["type"], mark["status"],
            mark["severity"], tuple(mark["pos_mm"] or ()))


def _picture(view, svg, annotations):
    window, ppm = annotations["window_mm"], annotations["px_per_mm"]

    def xy(pos):
        return (pos[0] - window[0]) * ppm, (pos[1] - window[1]) * ppm + TOP

    def text(x, y, content, colour="#e1e9ee", size=16):
        return f'<text x="{x:g}" y="{y:g}" fill="{colour}" font-size="{size}">{escape(content)}</text>'

    title = {"before": "Before   /   Work", "after": "After   /   Alternative",
             "overlay": "Copper changes   /   Registered overlay"}[view]
    caption = "Dashed red  /  Before      •      Solid green  /  After" if view == "overlay" else "Refilled copper"
    pair = annotations["measurements"].get(view)
    if pair:
        names = " to ".join(pad["ref"][:20] for pad in pair["pads"])
        caption += f"    /    {names}    /    Pad centres   {pair['distance_mm']:g} mm"
    # Reuse the canonical renderer's exact copper, arc and fill primitives inside
    # one shared viewport. All coordinates including KiCad DRC positions are in mm.
    body = svg[svg.index(">", svg.index("<svg ")) + 1:]
    # The renderer rounds each canvas side up to a whole pixel. Keep exact
    # registration to the common mathematical window in the three nested views.
    body = (f'<svg y="{TOP}" width="{WIDTH}" height="{HEIGHT}" '
            f'viewBox="{window[0]} {window[1]} {WIDTH/ppm} {HEIGHT/ppm}">' + body)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{TOP+HEIGHT+52}" '
             f'viewBox="0 0 {WIDTH} {TOP+HEIGHT+52}" font-family="Arial, sans-serif">',
             '<rect width="100%" height="100%" fill="#18222b"/>',
             text(28, 36, title, size=24), text(28, 68, caption, "#b1c3ce"),
             text(920, 38, "Removed DRC", TONES["removed"]), text(1070, 38, "Added DRC", TONES["added"]),
             text(1210, 38, "Partial view" if annotations["errors"] else "Diagnostic only", "#b1c3ce"),
             text(920, 68, f"All {len(annotations['layers'])} copper layers    /    {ppm:.3f} px per mm"),
             body]
    if pair:
        (ax, ay), (bx, by) = [xy(p["pos_mm"]) for p in pair["pads"]]
        parts.append(f'<path d="M{ax} {ay} L{bx} {by}" stroke="#fff" stroke-width="2" '
                     f'stroke-dasharray="6 4"><title>{escape(" to ".join(p["ref"] for p in pair["pads"]))}'
                     '</title></path>')

    labels, occupied = [], []
    groups = {}
    for i, item in enumerate(annotations["drc"], 1):
        # Both checks can report the very same violation. Share its label,
        # preserving each source, occurrence and position in the evidence index.
        groups.setdefault(_location_key(item), []).append(i)
    # Draw every marker, prioritise DRC labels. Dense regions retain full SVG
    # tooltips and an exact machine-readable index even if labels do not fit.
    for key in ("drc", "objects"):
        for i, mark in enumerate(annotations[key], 1):
            if (view != "overlay" and view != mark["side"]) or mark["pos_mm"] is None:
                continue
            x, y = xy(mark["pos_mm"])
            violation = key == "drc"
            colour = TONES[mark["change"] if violation else mark["side"]]
            uid = mark["uuid"]
            if violation:
                ids = groups[_location_key(mark)]
                if i != ids[0]:
                    continue
                name = "/".join(f"D{n}" for n in ids[:2]) + ("+" if len(ids) > 2 else "")
                label = f"{name}  {mark['type'][:23]}" + (" (excl)" if mark["status"] == "excluded" else "")
            else:
                label = f"#{i}  {uid[-8:]}"
            radius = 12 if violation else 6
            tooltip = escape(f"{label}   {uid}   {mark['change']}   {mark.get('mode', mark.get('kind'))}")
            parts.append(f'<circle cx="{x:.4f}" cy="{y:.4f}" r="{radius}" fill="none" stroke="{colour}" '
                         f'stroke-width="2.5"><title>{tooltip}</title></circle>')
            if len(labels) >= 24:
                continue
            width = 10 * len(label) + 16
            for offset in (-73, 48, -105, 80, -137, 112):
                left, top = (x + 16 if x + 16 + width < WIDTH else x - width - 16), y + offset
                if left < 0 or top < TOP or top + 25 > TOP + HEIGHT:
                    continue
                if any(a < left + width and left < b and abs(top - t) < 27 for a, b, t in occupied):
                    continue
                occupied.append((left, left + width, top))
                end = left if x < left else left + width
                labels.append(f'<path d="M{x} {y} L{end} {top+12}" stroke="{colour}" fill="none"/>'
                              f'<rect x="{left}" y="{top}" width="{width}" height="25" rx="4" fill="#13202b"/>'
                              + text(left+8, top+18, label, colour, 15))
                break
    parts.extend(labels)
    parts.append(text(28, TOP+HEIGHT+33, f"Window   {window[0]:.3f}, {window[1]:.3f}  to  "
                      f"{window[2]:.3f}, {window[3]:.3f} mm     /     # object index     D violation index"))
    parts.append(text(1110, TOP+HEIGHT+33, "See annotations.json for UUIDs", "#b1c3ce"))
    return "\n".join(parts + ["</svg>"]).encode("utf8")


def _draw(run, temp, summary, boards, diffs, pair):
    geometries = {}
    for side, board in boards.items():
        folder = temp / side
        folder.mkdir()
        hashes = summary["inputs"][side]
        _, _, geometry = pcb_build.extract_source(run, board, hashes, folder, 120, fills="refill")
        geometries[side] = geometry
    before, after = geometries["before"], geometries["after"]
    if before["layers"] != after["layers"]:
        raise ValueError("cannot register different layer stacks")
    diff = pcb_diff.diff(before, after, base_fills=FILLS, new_fills=FILLS)
    data = _require(diff, "geometry diff")
    summary["warnings"].extend(diff["warnings"])
    errors = summary["errors"]
    drc = _locations(diffs, errors)
    points = [mark["pos_mm"] for mark in drc if mark["pos_mm"] is not None]
    objects = _changes(data, points)
    measurements = {}
    if pair:
        for side, geometry in geometries.items():
            measurement = measurements[side] = _pair(geometry, pair)
            if measurement:
                points.extend(p["pos_mm"] for p in measurement["pads"])
            else:
                errors.append(f"{side} pad pair missing or ambiguous")
        ids = {tuple(p["uuid"].lower() for p in m["pads"]) for m in measurements.values() if m}
        if len(ids) > 1:
            errors.append("pad identities changed, distances are not comparable")
            measurements.clear()
    if not points or data["board"]["outline"] == "changed":
        for geometry in geometries.values():
            for poly in geometry["outline"]:
                points.extend(poly["outer"])
    window, ppm = _frame(points)
    summary.update(window_mm=window, px_per_mm=ppm, layers=before["layers"], fills=FILLS,
                   object_markers=len(objects), drc_markers=len(drc),
                   dimensions_px=[WIDTH, TOP + HEIGHT + 52])
    annotations = {"schema": "kai.compare-annotations/1", "objects": objects, "drc": drc,
                   "measurements": measurements, "geometry_hashes": diff["input_hashes"],
                   "drc_hashes": {mode: d.get("input_hashes") if d else None for mode, d in diffs.items()},
                   "errors": errors, "window_mm": window, "px_per_mm": ppm, "layers": before["layers"],
                   "fills": FILLS, "frame": before["frame"], "tolerance_mm": data["tolerance"],
                   "kicad_version": before["provenance"]["kicad_version"]}
    files = {}
    for view, geometry in {**geometries, "overlay": after}.items():
        folder = temp / ("render-" + view)
        folder.mkdir()
        rendered = _require(pcb_render.render(
            geometry, fills=FILLS, window=window, px_per_mm=ppm, out_dir=folder, formats=["svg"],
            overlay=diff if view == "overlay" else None), f"render {view}")
        raw = pcb_io._safe(run, folder / "render.svg", required=True)
        if raw.stat().st_size > 16 * 1024**2:
            raise ValueError("SVG exceeds 16 MiB rendering budget")
        content = raw.read_bytes()
        if hashlib.sha256(content).hexdigest() != rendered["files"][0]["sha256"]:
            raise ValueError("rendered geometry changed")
        files[view + ".svg"] = _picture(view, content.decode("utf8"), annotations)
    summary["png_renderer"] = pcb_render.available_png_renderer()
    if summary["png_renderer"]:
        try:
            images = {name[:-4] + ".png": pcb_render._rasterize_svg_to_png(svg, *summary["dimensions_px"])
                      for name, svg in files.items()}
            files.update(images)
        except Exception as exc:
            errors.append(f"PNG generation failed: {exc}")
    else:
        summary["warnings"].append("no PNG renderer installed, SVG only")
    files["annotations.json"] = json.dumps(annotations, allow_nan=False, indent=2).encode("utf8")
    return files


def render_overlay(run, out, base_pcb, new_pcb, drc_diff, pair, *, strict_diff=None):
    """Build a same-scale diagnostic set. A failed drawing never hides a gate result."""
    result = {"schema": SCHEMA, "complete": False, "files": [], "errors": [], "warnings": []}
    try:
        pcb_io._safe(run, out, folder=True, required=True)
        if not out.is_relative_to(run.reports):
            raise ValueError("expected a comparison report directory")
        boards = {"before": base_pcb, "after": new_pcb}
        result["inputs"] = {side: pcb_io.input_hashes(run, p) for side, p in boards.items()}
        temp = pcb_io.allocate_temp(run, "comparison")
        try:
            files = _draw(run, temp, result, boards, {"ordinary": drc_diff, "strict": strict_diff}, pair)
        finally:
            core.remove_tree(temp, run.path)
        for side, board in boards.items():
            pcb_io.check_input_hashes(run, board, result["inputs"][side])
        folder = pcb_io._safe(run, out / "overlay", folder=True)
        folder.mkdir()
        for name, content in files.items():
            path = pcb_io._safe(run, folder / name)
            with path.open("xb") as stream:
                stream.write(content)
            view, fmt = name.split(".")
            result["files"].append({"view": view, "format": fmt, "path": path.relative_to(run.path).as_posix(),
                                    "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()})
        result["complete"] = not result["errors"]
    except (Exception, SystemExit) as exc:
        result["errors"].append(f"{type(exc).__name__}: {str(exc)[:360]}")
    result["status"] = "complete" if result["complete"] else "incomplete"
    return result
