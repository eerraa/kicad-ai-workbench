"""Exact window queries over canonical PCB geometry, and the shared input layer of P3/P5/P6 diagnostics.

Public API (CLI wiring belongs to P10):
  query(geometry, *, fills, window=None, layers=None, nets=None, exclude_nets=None, refs=None,
        kinds=None, budgets=Budgets()) -> P1 result envelope, schema_version kai.pcb-query/1

Inputs (every consumer of this module): a canonical kai.pcb-geometry/1 dict, a complete successful P2
result envelope, a JSON path of either, or a pcb_snapshot.Snapshot, loaded and hashed as pcb_diff does
(a JSON file over budgets.max_input_bytes is refused before it is read). The geometry is validated;
unsupported items of a kind the call consumes (UNSUPPORTED_KINDS; footprints matched by a window or by
nets consume their pads) refuse the call with completeness "incomplete", an incomplete envelope
likewise; any other invalid input, an unknown
filter value or an unavailable fill state gives "error". Neither has ok=true or data. Invalid caller
parameter types raise ContractError before any input is read. Results are diagnostics only: they never
set a gate, final verdict or release status. No temporary files are written.

Fill state: fills ("saved" | "refilled") is required. Zones use fills[state], pads and vias
copper_by_fill[state] (plain copper only for a single-state extraction in that state); an unavailable
state is refused, never replaced by another (pcb_diff._resolve).

Tolerance: the input's recorded extraction tolerance (provenance.tolerance), never a parameter. Arcs are
true start/mid/end arcs; where a consumer needs them as polylines they are inscribed with a chord
deviation of at most the tolerance, with the stored endpoints kept exactly, and round caps/joins are
tessellated to the same bound.

Query semantics (no sampling, no hidden reference filters):
- window [x0, y0, x1, y1] (mm, board frame, x0 < x1, y0 < y1) is a closed box; None selects everything.
  Intersection is exact on the canonical data: polygons (pad/via copper, zone outlines and fills, copper
  graphics, courtyards) by GEOS predicates on their stored vertices and holes; a segment track hits when
  its centreline is within width/2 of the box; an arc track by its exact circle-to-box distance.
- Item hit layers are the copper layers (after the layers filter) on which the item has copper in the
  selected fill state that meets the window: tracks their layer, vias their span, pads their copper
  layers (an unflashed layer has no copper), copper graphics their layer. Zones hit by outline: layers
  are the zone's (filtered) layers when the outline meets the window, fill_layers those whose selected
  fill meets it; rule areas hit by outline only. Items without a hit layer are not listed.
- Footprints have no copper of their own: one matches the layers filter by its side's outer copper layer
  (F -> F.Cu, B -> B.Cu) and the window by its anchor, a courtyard polygon or the selected copper of one
  of its pads. A nets filter keeps footprints with a copper pad on a listed net; exclude_nets never drops
  a footprint.
- non_copper_pads (paste-only) are never copper: they match the window by their anchor and never match a
  layers filter.
- nets keeps netted items whose net is listed; exclude_nets drops netted items whose net is listed; refs
  keeps footprints with a listed reference and items they own (pads, non-copper pads, footprint zones,
  footprint copper graphics); board-level items have no reference and are dropped by a refs filter;
  kinds limits the kinds (KINDS). Unknown layers, nets and references are refused.
data: {"tolerance", "fills", "window", "filters", "counts" (per kind), "items" (records in KINDS order,
then UUID), "listing" (one concise line per item)}.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import time

import numpy as np
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point, Polygon, box

from .pcb_contract import ContractError, result_envelope, validate_geometry
from .pcb_diff import _Incomplete as Incomplete, _arc, _load, _resolve, track_length
from .pcb_snapshot import Snapshot


VERSION = "kai.pcb-query/1"
FILL_STATES = ("saved", "refilled")
KINDS = ("footprints", "pads", "non_copper_pads", "tracks", "vias", "zones", "copper_graphics")
COPPER_KINDS = ("pads", "tracks", "vias", "zones", "copper_graphics")
# Kind of an unsupported-item diagnostic (pcb_geometry_ops) that a use of a canonical kind requires.
UNSUPPORTED_KINDS = {"footprints": ("footprints", "courtyards"), "pads": ("pads",), "non_copper_pads": ("pads",),
                     "tracks": ("tracks",), "vias": ("vias",), "zones": ("zones",),
                     "copper_graphics": ("copper_graphics",), "outline": ("outline",)}
SIDE_LAYER = {"F": "F.Cu", "B": "B.Cu"}


@dataclass(frozen=True)
class Budgets:
    """Explicit limits of one call: wall clock; size of every JSON file input (paths and a Snapshot's geometry
    file, checked before the file is read; dicts are already in the caller's memory); candidate pairs and
    samples of spatial searches (charged before they are used, each spatial query returning at most the
    size of its tree); polyline points allocated for one arc. An overrun gives completeness
    timed_out/incomplete, never success."""
    timeout_s: float = 300.0
    max_input_bytes: int = 256 * 2**20
    max_pairs: int = 5_000_000
    max_arc_points: int = 100_000


class BudgetExceeded(RuntimeError):
    def __init__(self, reason, *, timed_out=False):
        super().__init__(reason)
        self.timed_out = timed_out


class Clock:
    """Deadline and pair budget of one call."""

    def __init__(self, started, budgets):
        self.budgets, self.deadline, self.pairs = budgets, started + budgets.timeout_s, 0

    def check(self):
        if time.perf_counter() >= self.deadline:
            raise BudgetExceeded("time budget exceeded", timed_out=True)

    def charge_pairs(self, count):
        self.pairs += int(count)
        if self.pairs > self.budgets.max_pairs:
            raise BudgetExceeded(f"more than {self.budgets.max_pairs} candidate pairs")
        self.check()


def check_budgets(budgets):
    if type(budgets) is not Budgets:
        raise ContractError("/parameters/budgets", "expected a Budgets instance")
    for key, value in asdict(budgets).items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ContractError("/parameters/budgets/" + key, "expected a positive finite number")
    return asdict(budgets)


def execute(version, source, parameters, budgets, compute):
    """compute(clock, hashes, warnings) -> data, wrapped in a P1 envelope; failures are never success-shaped."""
    started = time.perf_counter()
    clock, hashes, warnings, errors = Clock(started, budgets), {}, [], []
    data, completeness = None, "complete"
    try:
        data = compute(clock, hashes, warnings)
        clock.check()
    except Incomplete as exc:
        completeness, data = "incomplete", None
        errors.append({"path": exc.path, "reason": exc.reason})
    except BudgetExceeded as exc:
        completeness, data = ("timed_out" if exc.timed_out else "incomplete"), None
        errors.append({"path": "/budgets", "reason": str(exc)})
    except (ContractError, OSError, ValueError, GEOSException) as exc:
        completeness, data = "error", None
        errors.append({"path": getattr(exc, "path", "/" + version), "reason": str(getattr(exc, "reason", exc))})
    except (KeyError, TypeError, IndexError, AttributeError) as exc:
        # A structurally malformed JSON input (or a defect) still ends in a non-ok envelope.
        completeness, data = "error", None
        errors.append({"path": "/" + version, "reason": f"malformed input: {type(exc).__name__}: {exc}"})
    tool = f"{version}; {Path(source).name} sha256=" + hashlib.sha256(Path(source).read_bytes()).hexdigest()
    return result_envelope(
        schema_version=version, model_version=version, tool_version=tool,
        input_hashes=hashes or {"geometry": None}, parameters=parameters,
        elapsed_s=time.perf_counter() - started, data=data, completeness=completeness,
        warnings=warnings, errors=errors)


def refuse_like(result):
    """Raise the refusal of a non-ok P1 result with its completeness (incomplete stays incomplete)."""
    error = result["errors"][0] if result["errors"] else {"path": "/" + result["schema_version"],
                                                            "reason": "result is not ok"}
    raise (Incomplete if result["completeness"] in ("incomplete", "timed_out") else ContractError)(
        error["path"], error["reason"])


def check_input_size(value, role, budgets):
    """Refuse a JSON file input (a path, or a Snapshot's geometry file) over max_input_bytes before reading it."""
    path = value.geometry_path if type(value) is Snapshot else value if isinstance(value, (str, Path)) else None
    if path is not None and Path(path).stat().st_size > budgets.max_input_bytes:
        raise BudgetExceeded(f"{role} JSON exceeds max_input_bytes")


def content_hash(geometry):
    """SHA-256 of a geometry's canonical JSON (copper, fills and provenance), whatever form it was given in."""
    raw = json.dumps(geometry, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def required_kinds(kinds, *, windowed, nets):
    """Canonical kinds a selection consumes: its kinds, plus pads when footprints are matched through their
    pads' copper (a window) or their pads' nets."""
    used = set(kinds)
    if "footprints" in used and (windowed or nets is not None):
        used.add("pads")
    return sorted(used)


def load(value, role, kinds, hashes, budgets):
    """Validated canonical geometry of one input; unsupported items of the kinds used make it incomplete."""
    hashes.setdefault(role, None)
    check_input_size(value, role, budgets)
    geometry, hashes[role] = _load(value, role)
    required = sorted({u for kind in kinds for u in UNSUPPORTED_KINDS[kind]})
    try:
        validate_geometry(geometry, required_kinds=required)
    except ContractError as exc:
        error = Incomplete if exc.reason.startswith("unsupported required geometry") else ContractError
        raise error(f"/{role}{exc.path}", exc.reason) from None
    for key, digest in geometry["provenance"]["input_hashes"].items():
        hashes[f"{role}/{key}"] = digest
    return geometry


def resolve(geometry, fills, role):
    """kind -> {lower-case UUID: (item, selected pad/via copper or zone fill)} in the requested state only."""
    return _resolve(geometry, fills, role)


def names(value, name, *, empty=False):
    """None or a list of unique strings (a caller parameter)."""
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or any(not isinstance(v, str) or (not v and not empty) for v in value)
            or len(set(value)) != len(value)):
        raise ContractError("/parameters/" + name, "expected null or a list of unique names")
    return sorted(value)


def number(value, name, *, positive=True, minimum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or (positive and value <= 0) or (minimum is not None and value < minimum):
        raise ContractError("/parameters/" + name, "expected a finite number" + (" > 0" if positive else ""))
    return float(value)


def check_window(window, name="window"):
    if window is None:
        return None
    if (not isinstance(window, (list, tuple)) or len(window) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in window)
            or not (window[0] < window[2] and window[1] < window[3])):
        raise ContractError("/parameters/" + name, "expected [x0, y0, x1, y1] with x0 < x1 and y0 < y1")
    return [float(v) for v in window]


def known(values, allowed, name):
    """Refuse filter values the geometry does not have."""
    unknown = sorted(set(values or ()) - set(allowed))
    if unknown:
        raise ContractError("/parameters/" + name, "unknown in the geometry: " + ", ".join(map(repr, unknown)))


# --- geometry built from canonical items (shared with render, connectivity, bends and sensitive) ---

def quad_segs(radius, tolerance):
    """Segments per quarter circle whose inscribed chords deviate at most `tolerance` from the circle."""
    if radius <= tolerance:
        return 1
    return max(1, math.ceil((math.pi / 2) / (2 * math.acos(1 - tolerance / radius))))


def arc_points(track, tolerance, budgets):
    """Polyline inscribed in an arc (chord deviation <= tolerance), stored endpoints exact."""
    (cx, cy), radius, sweep = _arc(track)
    step = 2 * math.acos(max(-1.0, 1 - min(tolerance, radius) / radius))
    n = max(2, math.ceil(abs(sweep) / step))
    if n + 1 > budgets.max_arc_points:  # n chords allocate n + 1 points
        raise BudgetExceeded(f"arc {track.get('id')} needs more than {budgets.max_arc_points} polyline points")
    start = math.atan2(track["start"][1] - cy, track["start"][0] - cx)
    angles = start + np.arange(n + 1) * (sweep / n)
    points = np.column_stack((cx + radius * np.cos(angles), cy + radius * np.sin(angles)))
    points[0], points[-1] = track["start"], track["end"]
    return points


def centreline(track, tolerance, budgets):
    if track["kind"] == "segment":
        return LineString([track["start"], track["end"]])
    return LineString(arc_points(track, tolerance, budgets))


def stroke(track, tolerance, budgets, line=None):
    """Track copper: its centreline swept by a disk of the track width (round ends)."""
    line = centreline(track, tolerance, budgets) if line is None else line
    return line.buffer(track["width"] / 2, quad_segs=quad_segs(track["width"] / 2, tolerance))


def polygons(rings, path="/geometry"):
    """Canonical polygons (outer ring plus holes) as shapely polygons; invalid topology is refused."""
    out = []
    for ring in rings:
        poly = Polygon(ring["outer"], ring["holes"])
        if not poly.is_valid:
            raise ContractError(path, "invalid polygon topology; no silent geometry repair")
        out.append(poly)
    return out


def drill_shape(drill, tolerance):
    """A drill as its physical hole: a disk, or a slot capsule turned by the drill rotation."""
    x, y = drill["pos"]
    w, h = drill["size"]
    r = min(w, h) / 2
    half = abs(w - h) / 2
    if not half:
        return Point(x, y).buffer(r, quad_segs=quad_segs(r, tolerance))
    # KiCad's positive rotation is counterclockwise on screen, i.e. clockwise in the y-down board frame.
    a = math.radians(-drill["rotation"])
    ux, uy = (math.cos(a), math.sin(a)) if w > h else (-math.sin(a), math.cos(a))
    return LineString([(x - ux * half, y - uy * half), (x + ux * half, y + uy * half)]).buffer(
        r, quad_segs=quad_segs(r, tolerance))


def item_copper(kind, item, selected, tolerance, budgets):
    """{copper layer: [shapely polygons]} of a copper item in the selected fill state (rule areas: none)."""
    if kind == "tracks":
        return {item["layer"]: [stroke(item, tolerance, budgets)]}
    if kind == "copper_graphics":
        return {item["layer"]: polygons(item["polygons"])}
    if kind == "zones":
        return {} if item["rule_area"] else {l: polygons(selected.get(l, [])) for l in item["layers"]}
    return {l: polygons(selected.get(l, [])) for l in item["layers"]}


def record_copper(kind, record, tolerance, budgets):
    """{layer: polygons} of a P4 changed-copper before/after record, whose fill state P4 already selected."""
    return item_copper(kind, record, record.get("fill") if kind == "zones" else record.get("copper"),
                       tolerance, budgets)


def _box_distance(x, y, bounds):
    x0, y0, x1, y1 = bounds
    return math.hypot(max(x0 - x, 0.0, x - x1), max(y0 - y, 0.0, y - y1))


def arc_box_distance(track, bounds):
    """Exact distance from an arc's centreline to a closed axis-aligned box.

    The minimum is attained at an arc end, at the arc point towards a box corner, at an arc point on the
    perpendicular from the centre to an edge line, or where the circle meets an edge: every candidate is
    a point of the arc, so the smallest candidate distance is the true distance.
    """
    (cx, cy), r, sweep = _arc(track)
    start = math.atan2(track["start"][1] - cy, track["start"][0] - cx)

    def on_arc(x, y):
        t = (math.atan2(y - cy, x - cx) - start) % math.tau
        return t <= sweep if sweep > 0 else (-t) % math.tau <= -sweep
    x0, y0, x1, y1 = bounds
    points = []
    for qx, qy in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        d = math.hypot(qx - cx, qy - cy)
        if d:
            points.append((cx + r * (qx - cx) / d, cy + r * (qy - cy) / d))
    points += [(cx, cy + r), (cx, cy - r), (cx + r, cy), (cx - r, cy)]
    for value, lo, hi, horizontal in ((y0, x0, x1, True), (y1, x0, x1, True), (x0, y0, y1, False),
                                      (x1, y0, y1, False)):
        offset = value - (cy if horizontal else cx)
        if abs(offset) <= r:
            h = math.sqrt(r * r - offset * offset)
            for other in ((cx if horizontal else cy) - h, (cx if horizontal else cy) + h):
                if lo <= other <= hi:
                    points.append((other, value) if horizontal else (value, other))
    best = min(_box_distance(*track["start"], bounds), _box_distance(*track["end"], bounds))
    for x, y in points:
        if on_arc(x, y):
            best = min(best, _box_distance(x, y, bounds))
    return best


# --- selection shared by query and render ---

def check_filters(*, fills, window, layers, nets, exclude_nets, refs, kinds, allowed_kinds=KINDS):
    """Caller filters, type-checked before any input is read."""
    if fills is not None and fills not in FILL_STATES:
        raise ContractError("/parameters/fills", "expected 'saved' or 'refilled'")
    out = {"fills": fills, "window": check_window(window), "layers": names(layers, "layers"),
           "nets": names(nets, "nets", empty=True), "exclude_nets": names(exclude_nets, "exclude_nets", empty=True),
           "refs": names(refs, "refs"), "kinds": names(kinds, "kinds")}
    if out["kinds"] is not None and (not out["kinds"] or set(out["kinds"]) - set(allowed_kinds)):
        raise ContractError("/parameters/kinds", "expected null or a nonempty list of " + ", ".join(allowed_kinds))
    if out["nets"] and out["exclude_nets"] and set(out["nets"]) & set(out["exclude_nets"]):
        raise ContractError("/parameters/exclude_nets", "a net cannot be both selected and excluded")
    return out


def selected_fills(geometry, fills):
    """Infer only from a geometry that load() has already size-checked and validated."""
    return fills if fills is not None else (
        "refilled" if geometry["provenance"]["fill_mode"] == "refill" else "saved")


def admits(filters, kind, net, ref):
    """Whether the refs, nets and exclude_nets filters keep an item (footprints: refs only; module docstring)."""
    if filters["refs"] is not None and ref not in filters["refs"]:
        return False
    return kind == "footprints" or ((filters["nets"] is None or net in filters["nets"])
                                    and net not in (filters["exclude_nets"] or ()))


def select(geometry, filters, clock, budgets, allowed_kinds=KINDS):
    """[(kind, item, selected copper/fill, owner ref, hit layers, zone fill hit layers)] in KINDS/UUID order."""
    f = filters
    known(f["layers"], geometry["layers"] + ["F.CrtYd", "B.CrtYd"], "layers")
    known(f["nets"], geometry["nets"], "nets")
    known(f["exclude_nets"], geometry["nets"], "exclude_nets")
    refs_of = {fp["id"].lower(): fp["ref"] for fp in geometry["footprints"]}
    known(f["refs"], set(refs_of.values()), "refs")
    tolerance = geometry["provenance"]["tolerance"]
    sides = resolve(geometry, f["fills"], "geometry")
    window = None if f["window"] is None else box(*f["window"])
    kinds = f["kinds"] or allowed_kinds

    def layer_ok(layer):
        return f["layers"] is None or layer in f["layers"]

    def meets(polys):
        return any(window is None or p.intersects(window) for p in polys)
    pads_of, pad_nets = {}, {}
    if "footprints" in kinds:
        for item, selected in sides["pads"].values():
            pad_nets.setdefault(item["footprint"].lower(), set()).add(item["net"])
            for polys in item_copper("pads", item, selected, tolerance, budgets).values() if window is not None else ():
                pads_of.setdefault(item["footprint"].lower(), []).extend(polys)
    hits = []
    for kind in KINDS:
        if kind not in kinds:
            continue
        for uid, (item, selected) in sorted(sides[kind].items()):
            clock.check()
            owner = uid if kind == "footprints" else (item.get("footprint") or "").lower()
            ref = refs_of.get(owner)
            if not admits(f, kind, item.get("net"), ref):
                continue
            fill_layers = None
            if kind == "footprints":
                layer = SIDE_LAYER[item["side"]]
                if f["nets"] is not None and not pad_nets.get(uid, set()) & set(f["nets"]):
                    continue
                courtyard_hits = {l: rings for l, rings in item["courtyards"].items()
                                  if layer_ok(l) and meets(polygons(rings))}
                copper_hit = layer_ok(layer) and (
                    window is None or Point(item["pos"]).intersects(window)
                    or meets([p for rings in item["courtyards"].values() for p in polygons(rings)])
                    or meets(pads_of.get(uid, [])))
                if not copper_hit and not courtyard_hits:
                    continue
                layers = ([layer] if copper_hit else []) + (
                    sorted(courtyard_hits) if f["layers"] is not None else [])
                if f["layers"] is not None and (
                        not copper_hit or set(f["layers"]) & {"F.CrtYd", "B.CrtYd"}):
                    item = {**item, "courtyards": courtyard_hits}
            elif kind == "non_copper_pads":
                if f["layers"] is not None or not (window is None or Point(item["pos"]).intersects(window)):
                    continue
                layers = []
            elif kind == "tracks":
                if not layer_ok(item["layer"]):
                    continue
                if window is not None:
                    half = item["width"] / 2
                    distance = (LineString([item["start"], item["end"]]).distance(window) if item["kind"] == "segment"
                                else arc_box_distance(item, f["window"]))
                    if distance > half:
                        continue
                layers = [item["layer"]]
            elif kind == "zones":
                layers = [l for l in item["layers"] if layer_ok(l)]
                if not layers or not meets(polygons(item["outline"])):
                    continue
                fill_layers = [l for l, polys in item_copper(kind, item, selected, tolerance, budgets).items()
                               if l in layers and meets(polys)]
            else:
                copper = item_copper(kind, item, selected, tolerance, budgets)
                layers = [l for l in geometry["layers"] if l in copper and layer_ok(l) and meets(copper[l])]
                if not layers:
                    continue
            hits.append((kind, item, selected, ref, layers, fill_layers))
    return hits


def _fmt(point):
    return f"({point[0]:.4f}, {point[1]:.4f})"


def record(kind, item, ref, layers, fill_layers):
    """(JSON record, concise listing line) of one hit."""
    out = {"kind": kind, "id": item["id"], "ref": ref, "layers": layers}
    net = "" if kind == "footprints" else " net=" + json.dumps(item["net"])
    where = f"{kind} {item['id']}"
    if kind == "footprints":
        out.update(pos=item["pos"], rotation=item["rotation"], side=item["side"], locked=item["locked"],
                   courtyards=item["courtyards"])
        line = f"{where} {json.dumps(item['ref'])} side={item['side']} at {_fmt(item['pos'])} rot={item['rotation']:g}"
    elif kind in ("pads", "non_copper_pads"):
        out.update(net=item["net"], number=item["number"], pos=item["pos"], pad_kind=item["kind"],
                   plated=item["plated"])
        if kind == "pads":
            out["drill"] = item["drill"]
        else:
            out["technical_layers"] = item["technical_layers"]
        line = (f"{where} {json.dumps(ref)}.{json.dumps(item['number'])}{net} {item['kind']} at {_fmt(item['pos'])} "
                f"layers={','.join(layers or item.get('technical_layers', []))}")
    elif kind == "tracks":
        out.update(net=item["net"], track_kind=item["kind"], start=item["start"], end=item["end"],
                   width=item["width"], length=track_length(item))
        if item["kind"] == "arc":
            out["mid"] = item["mid"]
        via = f" via {_fmt(item['mid'])}" if item["kind"] == "arc" else ""
        line = (f"{where}{net} {item['layer']} {item['kind']} {_fmt(item['start'])}{via} -> {_fmt(item['end'])} "
                f"w={item['width']:g} len={out['length']:.4f}")
    elif kind == "vias":
        out.update(net=item["net"], pos=item["pos"], via_kind=item["kind"], span=item["layers"],
                   diameter=item["diameter"], drill=item["drill"])
        line = (f"{where}{net} {item['kind']} at {_fmt(item['pos'])} d={item['diameter']:g} drill={item['drill']:g} "
                f"layers={','.join(layers)}")
    elif kind == "zones":
        out.update(net=item["net"], rule_area=item["rule_area"], fill_layers=fill_layers)
        line = (f"{where}{net} {'rule area' if item['rule_area'] else 'zone'} layers={','.join(layers)} "
                f"fill={','.join(fill_layers) or '-'}")
    else:
        out.update(net=item["net"], graphic_kind=item["kind"])
        line = f"{where}{net} {item['layer']} {item['kind']}"
    return out, line + (f" owner={json.dumps(ref)}" if ref is not None and kind != "footprints" else "")


def query(geometry, *, fills, window=None, layers=None, nets=None, exclude_nets=None, refs=None, kinds=None,
          budgets=Budgets()) -> dict:
    """Items of a canonical geometry meeting a window and filters (module docstring); diagnostic only."""
    filters = check_filters(fills=fills, window=window, layers=layers, nets=nets, exclude_nets=exclude_nets,
                            refs=refs, kinds=kinds)
    parameters = dict(filters, budgets=check_budgets(budgets))

    def compute(clock, hashes, warnings):
        kinds = required_kinds(filters["kinds"] or KINDS, windowed=filters["window"] is not None,
                               nets=filters["nets"])
        g = load(geometry, "geometry", kinds, hashes, budgets)
        filters["fills"] = parameters["fills"] = selected_fills(g, fills)
        clock.check()
        items, listing = [], []
        counts = dict.fromkeys(filters["kinds"] or KINDS, 0)
        for kind, item, _, ref, hit_layers, fill_layers in select(g, filters, clock, budgets):
            entry, line = record(kind, item, ref, hit_layers, fill_layers)
            items.append(entry)
            listing.append(line)
            counts[kind] += 1
        return {"tolerance": g["provenance"]["tolerance"], "fills": filters["fills"], "window": filters["window"],
                "filters": {k: filters[k] for k in ("layers", "nets", "exclude_nets", "refs", "kinds")},
                "counts": counts, "items": items, "listing": listing}
    return execute(VERSION, __file__, parameters, budgets, compute)
