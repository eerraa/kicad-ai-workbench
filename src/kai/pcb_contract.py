"""Versioned, JSON-only PCB contracts (no pcbnew or optional dependencies).

Public validators return their input unchanged or raise ContractError. Error paths
are JSON pointers; ``errors`` is a list of {path, reason} dictionaries.

Geometry uses polygon objects {outer: [[x,y], ...], holes: [ring, ...]}.
Rings are implicitly closed, in the board's native XY frame, in mm. Copper,
courtyards and fills are layer-name -> polygon-list maps, never flattened rings.
Hashes are {board: SHA256, project: SHA256|null, rules: SHA256|null}; null
means that the corresponding file does not exist, not an unchecked file.

Delta operations use exact UUIDs in ``id``. Placement ``value`` retains kai
place's [x_mm, y_mm, rotation_deg, "F"|"B"] representation. ``new_nets`` is
an explicit list of names. Validation needs the bound canonical geometry:
refs and pad numbers must already have been resolved to exact IDs.

Envelope input_hashes is a flat role/path -> SHA256|null map (so comparisons
can record both base and new boards and query/spec files). Geometry/delta
bindings specifically require the board/project/rules triple above.
Output producers wrap their payload with result_envelope; input geometry and
delta documents themselves are not execution results. Only complete results
have ok=true and expose data. Partial payloads use the separate partial field.
Complete delta (edit) results are validated only against the caller's
authoritative source geometry or its provenance (delta_source), never against
provenance the payload declares about itself.
"""
from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping
from typing import Any

GEOMETRY_SCHEMA = "kai.pcb-geometry/1"
DELTA_SCHEMA = "kai.pcb-delta/1"
PATCH_SCHEMA = "kai.pcb-delta/2"
RESULT_SCHEMA = "kai.pcb-result/1"
_SHA = re.compile(r"[0-9a-fA-F]{64}")


class ContractError(ValueError):
    """A machine-readable validation failure, with JSON-pointer field location."""

    def __init__(self, path: str, reason: str):
        self.path, self.reason = path, reason
        self.errors = [{"path": path, "reason": reason}]
        super().__init__(f"{path or '/'}: {reason}")


def _fail(path, reason):
    raise ContractError(path, reason)


def _at(path, key):
    return path + "/" + str(key).replace("~", "~0").replace("/", "~1")


def _object(value, path, required, optional=()):
    if not isinstance(value, dict):
        _fail(path, "expected object")
    for key in required:
        if key not in value:
            _fail(_at(path, key), "required field missing")
    for key in value:
        if key not in required and key not in optional:
            _fail(_at(path, key), "unknown field")


def _list(value, path):
    if not isinstance(value, list):
        _fail(path, "expected array")
    return value


def _text(value, path, empty=False):
    if not isinstance(value, str) or (not value and not empty):
        _fail(path, "expected string" if empty else "expected non-empty string")


def _number(value, path, minimum=None, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(path, "expected finite number")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        _fail(path, "expected finite number")
    if (minimum is not None and value < minimum) or (positive and value <= 0):
        _fail(path, "expected positive dimension" if positive else f"must be >= {minimum}")


def _bool(value, path):
    if not isinstance(value, bool):
        _fail(path, "expected boolean")


def _choice(value, path, choices):
    if value not in choices:
        _fail(path, f"expected one of {tuple(choices)}")


def _point(value, path):
    if not isinstance(value, list) or len(value) != 2:
        _fail(path, "expected [x, y]")
    for i, n in enumerate(value):
        _number(n, _at(path, i))


def _uuid(value, path, nullable=False):
    if nullable and value is None:
        return
    _text(value, path)
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        _fail(path, "expected full UUID")
    if str(parsed) != value.lower():
        _fail(path, "expected full hyphenated UUID")


def _sha256(value, path):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        _fail(path, "expected SHA-256 hex digest")


def validate_hashes(value, path="/input_hashes"):
    """Validate board/project/rules SHA-256 bindings, returning value unchanged."""
    _object(value, path, ("board", "project", "rules"))
    for key, digest in value.items():
        if key != "board" and digest is None:
            continue
        if not isinstance(digest, str) or not _SHA.fullmatch(digest):
            _fail(_at(path, key), "expected SHA-256 hex digest")
    return value


def _json(value, path):
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, (int, float)):
        _number(value, path)
    elif isinstance(value, list):
        for i, entry in enumerate(value):
            _json(entry, _at(path, i))
    elif isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for key, entry in value.items():
            _json(entry, _at(path, key))
    else:
        _fail(path, "expected JSON value")


def result_envelope(*, schema_version: str, model_version: str, tool_version: str,
                    input_hashes: dict, parameters: dict, elapsed_s: float,
                    data=None, completeness: str = "complete", warnings=(), errors=(),
                    delta_source=None) -> dict:
    """Build and validate an execution result; non-complete data becomes partial.

    delta_source: for DELTA_SCHEMA results, the source geometry or its provenance (see validate_result).
    """
    complete = completeness == "complete"
    result = {
        "schema": RESULT_SCHEMA, "schema_version": schema_version,
        "model_version": model_version, "tool_version": tool_version,
        "input_hashes": input_hashes, "parameters": parameters, "elapsed_s": elapsed_s,
        "completeness": completeness, "ok": complete, "warnings": list(warnings),
        "errors": list(errors), "data": data if complete else None,
        "partial": None if complete else data,
    }
    return validate_result(result, delta_source=delta_source)


def validate_result(value: dict, *, delta_source=None) -> dict:
    """Reject contradictory success/completeness and non-JSON result metadata.

    A complete DELTA_SCHEMA result needs delta_source, the authoritative source geometry the delta was
    applied to or that geometry's provenance (validate_delta_result); without it the result is refused.
    """
    fields = ("schema", "schema_version", "model_version", "tool_version", "input_hashes",
              "parameters", "elapsed_s", "completeness", "ok", "warnings", "errors", "data", "partial")
    _object(value, "", fields)
    _choice(value["schema"], "/schema", (RESULT_SCHEMA,))
    for key in ("schema_version", "model_version", "tool_version"):
        _text(value[key], _at("", key))
    hashes = value["input_hashes"]
    if not isinstance(hashes, dict) or not hashes:
        _fail("/input_hashes", "expected non-empty input role/path to SHA-256 map")
    for key, digest in hashes.items():
        _text(key, "/input_hashes")
        if digest is not None and (not isinstance(digest, str) or not _SHA.fullmatch(digest)):
            _fail(_at("/input_hashes", key), "expected SHA-256 hex digest or null for absent input")
    if not isinstance(value["parameters"], dict):
        _fail("/parameters", "expected object")
    _number(value["elapsed_s"], "/elapsed_s", minimum=0)
    _choice(value["completeness"], "/completeness", ("complete", "incomplete", "timed_out", "error"))
    _bool(value["ok"], "/ok")
    for i, warning in enumerate(_list(value["warnings"], "/warnings")):
        _text(warning, f"/warnings/{i}")
    for i, error in enumerate(_list(value["errors"], "/errors")):
        p = f"/errors/{i}"
        _object(error, p, ("path", "reason"))
        _text(error["path"], p + "/path", empty=True)
        _text(error["reason"], p + "/reason")
    complete = value["completeness"] == "complete"
    if value["ok"] != complete or (complete and value["errors"]):
        _fail("/ok", "success requires complete computation with no errors")
    if not complete and value["data"] is not None:
        _fail("/data", "incomplete results may expose only partial data")
    if complete and value["partial"] is not None:
        _fail("/partial", "complete result cannot carry partial data")
    _json(value, "")
    if complete and value["schema_version"] == GEOMETRY_SCHEMA:
        validate_geometry(value["data"])
        for key, digest in value["data"]["provenance"]["input_hashes"].items():
            if key not in hashes:
                _fail(_at("/input_hashes", key), "geometry provenance hash missing from envelope")
            bound = hashes[key]
            if (digest.lower() if digest else None) != (bound.lower() if bound else None):
                _fail(_at("/input_hashes", key), "envelope hash contradicts geometry provenance")
    if complete and value["schema_version"] in (DELTA_SCHEMA, PATCH_SCHEMA):
        if delta_source is None:
            _fail("/data/provenance", "delta results are validated only against the caller's source geometry")
        validate_delta_result(value["data"], delta_source)
    return value


def _cross(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _segments_intersect(a, b, c, d):
    if (max(a[0], b[0]) < min(c[0], d[0]) or max(c[0], d[0]) < min(a[0], b[0])
            or max(a[1], b[1]) < min(c[1], d[1]) or max(c[1], d[1]) < min(a[1], b[1])):
        return False
    ab_c, ab_d, cd_a, cd_b = _cross(a, b, c), _cross(a, b, d), _cross(c, d, a), _cross(c, d, b)
    return ((ab_c <= 0 <= ab_d or ab_d <= 0 <= ab_c)
            and (cd_a <= 0 <= cd_b or cd_b <= 0 <= cd_a))


def _ring(value, path):
    ring = _list(value, path)
    if len(ring) < 3:
        _fail(path, "ring needs at least three vertices")
    for i, point in enumerate(ring):
        _point(point, _at(path, i))
    ring = ring[:-1] if ring[0] == ring[-1] else ring
    if len({tuple(p) for p in ring}) < 3:
        _fail(path, "ring needs three distinct vertices")
    edges = list(zip(ring, ring[1:] + ring[:1]))
    for i, (a, b) in enumerate(edges):
        if a == b:
            _fail(path, "ring has a zero-length edge")
        c = ring[(i + 2) % len(ring)]
        if _cross(a, b, c) == 0 and ((a[0] - b[0]) * (c[0] - b[0])
                                                   + (a[1] - b[1]) * (c[1] - b[1])) > 0:
            _fail(path, "ring has overlapping adjacent edges")
    # Sweep in x: only edges whose bounding boxes touch go to the exact test, which refuses every other pair anyway.
    boxes = sorted((min(a[0], b[0]), max(a[0], b[0]), min(a[1], b[1]), max(a[1], b[1]), i)
                   for i, (a, b) in enumerate(edges))
    active = []
    for box in boxes:
        left, _, low, high, i = box
        active = [e for e in active if e[1] >= left]
        for _, _, other_low, other_high, j in active:
            if (other_low <= high and other_high >= low and abs(i - j) not in (1, len(edges) - 1)
                    and _segments_intersect(*edges[i], *edges[j])):
                _fail(path, "ring self-intersects")
        active.append(box)
    area2 = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, ring[1:] + ring[:1]))
    if area2 == 0:
        _fail(path, "ring has zero area")


def _polygons(value, path):
    for i, poly in enumerate(_list(value, path)):
        p = _at(path, i)
        _object(poly, p, ("outer", "holes"))
        _ring(poly["outer"], p + "/outer")
        for j, hole in enumerate(_list(poly["holes"], p + "/holes")):
            _ring(hole, p + f"/holes/{j}")


def _layer_map(value, path, layers, *, nonempty=False):
    if not isinstance(value, dict) or (nonempty and not value):
        _fail(path, "expected non-empty layer map" if nonempty else "expected layer map")
    for layer, polys in value.items():
        _choice(layer, _at(path, layer), layers)
        _polygons(polys, _at(path, layer))


def _layers(value, path, enabled):
    values = _list(value, path)
    if not values or any(not isinstance(x, str) for x in values) or len(set(values)) != len(values):
        _fail(path, "expected non-empty unique layer names")
    for i, layer in enumerate(values):
        _choice(layer, _at(path, i), enabled)


def _locked(item, path):
    _bool(item["locked"], path + "/locked")
    _uuid(item["group"], path + "/group", nullable=True)


def _net(value, path, nets):
    _text(value, path, empty=True)
    if value not in nets:
        _fail(path, "unknown net")


def _dimensions(value, path):
    _point(value, path)
    for i, n in enumerate(value):
        _number(n, _at(path, i), positive=True)


def _track(item, path, layers, nets, *, identity=True, tolerance=1e-9):
    fields = ("net", "layer", "kind", "start", "end", "width")
    if identity:
        fields += ("id", "length", "locked", "group")
    _object(item, path, fields, ("mid",))
    _choice(item["kind"], path + "/kind", ("segment", "arc"))
    _net(item["net"], path + "/net", nets)
    _choice(item["layer"], path + "/layer", layers)
    for key in ("start", "end"):
        _point(item[key], path + "/" + key)
    _number(item["width"], path + "/width", positive=True)
    if item["kind"] == "arc":
        if "mid" not in item:
            _fail(path + "/mid", "arc midpoint required")
        _point(item["mid"], path + "/mid")
        a, b, c = item["start"], item["mid"], item["end"]
        if (b[0] - a[0]) * (c[1] - a[1]) == (b[1] - a[1]) * (c[0] - a[0]):
            _fail(path + "/mid", "arc points must not be collinear")
    elif "mid" in item:
        _fail(path + "/mid", "segment has no midpoint")
    elif item["start"] == item["end"]:
        _fail(path + "/end", "segment has zero length")
    if identity:
        _number(item["length"], path + "/length", positive=True)
        if item["kind"] == "segment":
            expected = math.dist(item["start"], item["end"])
        else:
            a, b, c = item["start"], item["mid"], item["end"]
            bx, by, cx, cy = b[0] - a[0], b[1] - a[1], c[0] - a[0], c[1] - a[1]
            cross = bx * cy - by * cx
            ux = ((bx * bx + by * by) * cy - (cx * cx + cy * cy) * by) / (2 * cross)
            uy = (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / (2 * cross)
            start = math.atan2(-uy, -ux)
            mid = (math.atan2(by - uy, bx - ux) - start) % math.tau
            end = (math.atan2(cy - uy, cx - ux) - start) % math.tau
            sweep = end if mid < end else math.tau - end
            expected = math.hypot(ux, uy) * sweep
        if not math.isclose(item["length"], expected, rel_tol=1e-9, abs_tol=tolerance):
            _fail(path + "/length", "length does not match segment/arc geometry")
        _locked(item, path)


def _via(item, path, layers, nets, *, identity=True):
    fields = ("net", "pos", "kind", "layers", "diameter", "drill", "copper")
    if identity:
        fields += ("id", "locked", "group")
    _object(item, path, fields, ("copper_by_fill",) if identity else ())
    _net(item["net"], path + "/net", nets)
    _point(item["pos"], path + "/pos")
    _choice(item["kind"], path + "/kind", ("through", "blind_buried", "micro"))
    _layers(item["layers"], path + "/layers", layers)
    span = item["layers"]
    indices = [layers.index(layer) for layer in span]
    if len(span) < 2 or indices != list(range(indices[0], indices[-1] + 1)):
        _fail(path + "/layers", "via span must be contiguous, in enabled stack order")
    if item["kind"] == "through" and span != layers:
        _fail(path + "/layers", "through via must span every enabled copper layer")
    if item["kind"] == "micro" and len(span) != 2:
        _fail(path + "/layers", "microvia must span two adjacent layers")
    for key in ("diameter", "drill"):
        _number(item[key], path + "/" + key, positive=True)
    if item["drill"] >= item["diameter"]:
        _fail(path + "/drill", "drill must be smaller than copper diameter")
    _layer_map(item["copper"], path + "/copper", span, nonempty=True)
    if set(item["copper"]) != set(span):
        _fail(path + "/copper", "per-layer geometry required for entire via span")
    if identity:
        _locked(item, path)


def _copper_layers(layers, path):
    _list(layers, path)
    if not layers or any(not isinstance(x, str) or not re.fullmatch(r"(F|B|In[1-9][0-9]*)\.Cu", x)
                         for x in layers):
        _fail(path, "expected actual enabled copper layer names")
    if len(set(layers)) != len(layers):
        _fail(path, "duplicate layer")


def _copper_by_fill(item, path, fill_mode):
    """Optional additive saved/refilled annular-ring states, never guessed."""
    if "copper_by_fill" not in item:
        return
    states = item["copper_by_fill"]
    p = path + "/copper_by_fill"
    _object(states, p, ("saved", "refilled"))
    for key, polygons in states.items():
        if polygons is not None:
            _layer_map(polygons, p + "/" + key, item["layers"])
            if set(polygons) != set(item["layers"]):
                _fail(p + "/" + key, "per-layer copper required for this fill state")
    required = {None: (), "saved": ("saved",), "refill": ("refilled",), "both": ("saved", "refilled")}
    for key in required[fill_mode]:
        if states[key] is None:
            _fail(p + "/" + key, "requested copper fill state missing")
    selected = "saved" if fill_mode == "saved" or (fill_mode is None and states["refilled"] is None) else "refilled"
    if states[selected] is None or item["copper"] != states[selected]:
        _fail(path + "/copper", "copper must equal the selected saved/refilled state")


def _item(item, p, kind, layers, nets, *, fill_mode=None, tolerance=1e-9, unsupported_copper=False):
    """Shared canonical item schemas for geometry and exact delta snapshots."""
    if kind == "footprints":
        _object(item, p, ("id", "ref", "pos", "rotation", "side", "courtyards",
                          "reference_text", "locked", "group"))
        _text(item["ref"], p + "/ref")
        _point(item["pos"], p + "/pos")
        _number(item["rotation"], p + "/rotation")
        _choice(item["side"], p + "/side", ("F", "B"))
        _layer_map(item["courtyards"], p + "/courtyards", ("F.CrtYd", "B.CrtYd"))
        text = item["reference_text"]
        _object(text, p + "/reference_text", ("pos", "rotation", "layer"))
        _point(text["pos"], p + "/reference_text/pos")
        _number(text["rotation"], p + "/reference_text/rotation")
        _text(text["layer"], p + "/reference_text/layer")
        _locked(item, p)
    elif kind in ("pads", "non_copper_pads"):
        fields = ("id", "footprint", "number", "net", "pos", "rotation", "kind",
                  "plated", "layers", "copper", "drill", "clearance", "locked", "group")
        if kind == "non_copper_pads":
            fields += ("technical_layers",)
        _object(item, p, fields, ("copper_by_fill",) if kind == "pads" else ())
        _uuid(item["footprint"], p + "/footprint")
        _text(item["number"], p + "/number", empty=True)
        _net(item["net"], p + "/net", nets)
        _point(item["pos"], p + "/pos")
        _number(item["rotation"], p + "/rotation")
        _choice(item["kind"], p + "/kind", ("smd", "thru_hole", "np_thru_hole", "connect"))
        _bool(item["plated"], p + "/plated")
        if item["plated"] != (item["kind"] == "thru_hole"):
            _fail(p + "/plated", "plating must agree with physical pad type")
        if kind == "non_copper_pads":
            if item["layers"] != [] or item["copper"] != {}:
                _fail(p + "/copper", "non-copper pads cannot declare copper or copper layers")
            _choice(item["kind"], p + "/kind", ("smd", "connect"))
            technical = _list(item["technical_layers"], p + "/technical_layers")
            if (not technical or any(not isinstance(l, str) or not l or l.endswith(".Cu") for l in technical)
                    or len(set(technical)) != len(technical)):
                _fail(p + "/technical_layers", "expected unique non-copper layer identifiers")
        else:
            _layers(item["layers"], p + "/layers", layers)
        _layer_map(item["copper"], p + "/copper", item["layers"])
        if not unsupported_copper and set(item["copper"]) != set(item["layers"]):
            _fail(p + "/copper", "per-layer geometry required for every declared pad layer")
        drill = item["drill"]
        if drill is not None:
            _object(drill, p + "/drill", ("shape", "pos", "size", "rotation"))
            _choice(drill["shape"], p + "/drill/shape", ("circle", "slot"))
            _point(drill["pos"], p + "/drill/pos")
            _dimensions(drill["size"], p + "/drill/size")
            _number(drill["rotation"], p + "/drill/rotation")
            if drill["shape"] == "circle" and drill["size"][0] != drill["size"][1]:
                _fail(p + "/drill/size", "circular drill needs equal dimensions")
        if (drill is None) != (item["kind"] not in ("thru_hole", "np_thru_hole")):
            _fail(p + "/drill", "drill must agree with physical pad type")
        _object(item["clearance"], p + "/clearance", ("pad", "footprint"))
        for key, number in item["clearance"].items():
            if number is not None:
                _number(number, p + "/clearance/" + key, minimum=0)
        _locked(item, p)
        _copper_by_fill(item, p, fill_mode)
    elif kind == "tracks":
        _track(item, p, layers, nets, tolerance=tolerance)
    elif kind == "vias":
        _via(item, p, layers, nets)
        _copper_by_fill(item, p, fill_mode)
    elif kind == "copper_graphics":
        _object(item, p, ("id", "footprint", "kind", "layer", "net", "polygons", "locked", "group"))
        _uuid(item["footprint"], p + "/footprint", nullable=True)
        _choice(item["kind"], p + "/kind", ("shape", "text"))
        _choice(item["layer"], p + "/layer", layers)
        _net(item["net"], p + "/net", nets)
        _polygons(item["polygons"], p + "/polygons")
        _locked(item, p)
    else:
        _object(item, p, ("id", "footprint", "net", "layers", "outline", "rule_area",
                          "rules", "fills", "locked", "group"), ("name",))
        _uuid(item["footprint"], p + "/footprint", nullable=True)
        if "name" in item:  # absent in geometry of earlier versions
            _text(item["name"], p + "/name", empty=True)
        _net(item["net"], p + "/net", nets)
        _layers(item["layers"], p + "/layers", layers)
        _polygons(item["outline"], p + "/outline")
        _bool(item["rule_area"], p + "/rule_area")
        _object(item["rules"], p + "/rules", ("tracks", "vias", "pads", "copperpour", "footprints"))
        for key, flag in item["rules"].items():
            _bool(flag, p + "/rules/" + key)
        _object(item["fills"], p + "/fills", ("saved", "refilled"))
        for key, polygons in item["fills"].items():
            if polygons is not None:
                _layer_map(polygons, p + "/fills/" + key, item["layers"])
        needed = {None: (), "saved": ("saved",), "refill": ("refilled",), "both": ("saved", "refilled")}
        for key in needed[fill_mode]:
            if item["fills"][key] is None:
                _fail(p + "/fills/" + key, "requested fill provenance missing; use empty layer map for no fill")
        _locked(item, p)


def _provenance(value, path):
    _object(value, path, ("input_hashes", "kicad_version", "tolerance", "fill_mode", "simulated_removals"))
    validate_hashes(value["input_hashes"], path + "/input_hashes")
    _text(value["kicad_version"], path + "/kicad_version")
    _number(value["tolerance"], path + "/tolerance", positive=True)
    _choice(value["fill_mode"], path + "/fill_mode", ("saved", "refill", "both"))
    removals = _list(value["simulated_removals"], path + "/simulated_removals")
    for i, uid in enumerate(removals):
        _uuid(uid, path + f"/simulated_removals/{i}")
    if len({u.lower() for u in removals}) != len(removals):
        _fail(path + "/simulated_removals", "duplicate UUID")
    return value


def validate_geometry(value: dict, *, required_kinds=None) -> dict:
    """Validate canonical geometry; refuse unsupported required kinds.

    None means every unsupported item is required (safe consumer default).
    An extractor can pass () to retain explicit unsupported diagnostics.
    Layer arrays are in physical front-to-back stack order. No layers inferred.
    Additive fields in /1: non_copper_pads (pad metadata plus technical_layers,
    no copper/drill), copper_graphics (owner/kind/layer/net/polygons/lock/group),
    and pad/via copper_by_fill (saved/refilled layer maps or null). copper selects
    saved in saved mode, refilled in refill/both; consumers selecting saved fills
    from a both snapshot must also select copper_by_fill.saved.
    """
    fields = ("schema", "provenance", "units", "frame", "layers", "nets", "outline",
              "footprints", "pads", "tracks", "vias", "zones", "unsupported")
    _object(value, "", fields, ("non_copper_pads", "copper_graphics"))
    _choice(value["schema"], "/schema", (GEOMETRY_SCHEMA,))
    prov = _provenance(value["provenance"], "/provenance")
    removals = prov["simulated_removals"]
    _choice(value["units"], "/units", ("mm",))
    _object(value["frame"], "/frame", ("origin", "x_axis", "y_axis"))
    _point(value["frame"]["origin"], "/frame/origin")
    _choice(value["frame"]["x_axis"], "/frame/x_axis", ("right",))
    _choice(value["frame"]["y_axis"], "/frame/y_axis", ("down",))
    layers = _list(value["layers"], "/layers")
    _copper_layers(layers, "/layers")
    nets = _list(value["nets"], "/nets")
    for i, net in enumerate(nets):
        _text(net, f"/nets/{i}", empty=True)
    if len(set(nets)) != len(nets):
        _fail("/nets", "duplicate net")
    _polygons(value["outline"], "/outline")
    unsupported_pads = set()
    for i, item in enumerate(_list(value["unsupported"], "/unsupported")):
        p = f"/unsupported/{i}"
        _object(item, p, ("id", "kind", "reason"))
        _uuid(item["id"], p + "/id", nullable=True)
        _text(item["kind"], p + "/kind")
        _text(item["reason"], p + "/reason")
        if item["kind"] == "pads" and item["id"] is not None:
            unsupported_pads.add(item["id"].lower())
    ids, owners = {}, set()
    for kind in ("footprints", "pads", "tracks", "vias", "zones", "non_copper_pads", "copper_graphics"):
        for i, item in enumerate(_list(value.get(kind, []), "/" + kind)):
            p = f"/{kind}/{i}"
            if not isinstance(item, dict) or "id" not in item:
                _fail(p + "/id", "full UUID required")
            _uuid(item["id"], p + "/id")
            uid = item["id"].lower()
            if uid in ids or uid in {u.lower() for u in removals}:
                _fail(p + "/id", "duplicate or simulated-removed UUID")
            ids[uid] = kind
            if kind == "footprints":
                owners.add(uid)
            _item(item, p, kind, layers, nets, fill_mode=prov["fill_mode"], tolerance=prov["tolerance"],
                  unsupported_copper=kind == "pads" and uid in unsupported_pads)
    for kind in ("pads", "zones", "non_copper_pads", "copper_graphics"):
        for i, item in enumerate(value.get(kind, [])):
            if item["footprint"] is not None and item["footprint"].lower() not in owners:
                _fail(f"/{kind}/{i}/footprint", "unknown footprint UUID")
    for i, item in enumerate(value["unsupported"]):
        p = f"/unsupported/{i}"
        if required_kinds is None or item["kind"] in required_kinds:
            _fail(p, "unsupported required geometry: " + item["reason"])
    return value


def _snapshot(item, path, *, tolerance=1e-9):
    if "kind" in item:
        kinds = {"smd": "pads", "thru_hole": "pads", "np_thru_hole": "pads", "connect": "pads",
                 "segment": "tracks", "arc": "tracks",
                 "through": "vias", "blind_buried": "vias", "micro": "vias",
                 "shape": "copper_graphics", "text": "copper_graphics"}
        _text(item["kind"], path + "/kind")
        _choice(item["kind"], path + "/kind", kinds)
        kind = kinds[item["kind"]]
        if kind == "pads" and "technical_layers" in item:
            kind = "non_copper_pads"
    elif "ref" in item:
        kind = "footprints"
    elif "rule_area" in item:
        kind = "zones"
    else:
        _fail(path, "expected complete canonical item snapshot")
    single_layer = kind in ("tracks", "copper_graphics")
    layers = [item.get("layer")] if single_layer else item.get("layers", [])
    if kind not in ("footprints", "non_copper_pads"):
        _copper_layers(layers, path + ("/layer" if single_layer else "/layers"))
    _item(item, path, kind, layers, [item.get("net")], tolerance=tolerance)


def _source_provenance(source):
    """Provenance of the caller's source: a canonical geometry document or a provenance object."""
    try:
        if isinstance(source, dict) and "schema" in source:
            return validate_geometry(source)["provenance"]
        return _provenance(source, "")
    except ContractError as exc:
        raise ContractError("/source" + exc.path, exc.reason) from None


def validate_delta_result(value: dict, source: dict) -> dict:
    """Validate edit-result payloads carried by a DELTA_SCHEMA result envelope.

    changes contains {id, before, after}; before/after are full item snapshots
    (null on addition/removal), not summaries. The executor is responsible for
    capturing those exact snapshots and independently verifying the mutation.
    locked_changes and critical_net_changes list affected exact UUIDs.
    provenance is required: producers copy the source geometry's provenance.
    source is the caller's authority, the canonical geometry the delta was
    applied to or that geometry's provenance: the payload's input hashes and
    extraction tolerance must equal it, and snapshots use its tolerance.
    """
    _object(value, "", ("provenance", "changes", "generated_ids", "locked_changes", "critical_net_changes"))
    authority = _source_provenance(source)
    declared = _provenance(value["provenance"], "/provenance")
    for key, digest in authority["input_hashes"].items():
        claim = declared["input_hashes"][key]
        if (claim.lower() if claim else None) != (digest.lower() if digest else None):
            _fail("/provenance/input_hashes/" + key, "result is not bound to the source geometry's input")
    if declared["tolerance"] != authority["tolerance"]:
        _fail("/provenance/tolerance", "result tolerance differs from the source geometry's extraction tolerance")
    tolerance = authority["tolerance"]
    changed, added = set(), set()
    for i, change in enumerate(_list(value["changes"], "/changes")):
        p = f"/changes/{i}"
        _object(change, p, ("id", "before", "after"))
        _uuid(change["id"], p + "/id")
        uid = change["id"].lower()
        if uid in changed:
            _fail(p + "/id", "duplicate changed UUID")
        changed.add(uid)
        if change["before"] is None and change["after"] is None:
            _fail(p, "change needs before or after item")
        if change["before"] is None:
            added.add(uid)
        for key in ("before", "after"):
            snapshot = change[key]
            if snapshot is not None:
                if not isinstance(snapshot, dict) or "id" not in snapshot:
                    _fail(p + "/" + key, "expected exact item snapshot with UUID")
                _uuid(snapshot["id"], p + "/" + key + "/id")
                if snapshot["id"].lower() != uid:
                    _fail(p + "/" + key + "/id", "snapshot UUID differs from changed item")
                _snapshot(snapshot, p + "/" + key, tolerance=tolerance)
                _json(snapshot, p + "/" + key)
    for key in ("generated_ids", "locked_changes", "critical_net_changes"):
        seen = set()
        for i, uid in enumerate(_list(value[key], "/" + key)):
            _uuid(uid, f"/{key}/{i}")
            uid = uid.lower()
            if uid in seen or uid not in changed:
                _fail(f"/{key}/{i}", "duplicate or unchanged UUID")
            seen.add(uid)
        if key == "generated_ids" and seen != added:
            _fail("/generated_ids", "must list exactly the added item UUIDs")
    return value


_RESERVED_FIELDS = frozenset(("Reference", "Value", "Footprint"))
_MANDATORY_FIELDS = frozenset(("Reference", "Value", "Footprint", "Datasheet", "Description"))
_FOOTPRINT_FLAG_KEYS = ("dnp", "exclude_from_bom", "exclude_from_pos_files", "board_only")
_PLAIN_FP_NAME = re.compile(r"^[^\\/:*?\"<>|\x00]+$")


def _validate_footprint_flags(flags: Any, path: str, *, require_all: bool) -> None:
    if not isinstance(flags, dict):
        _fail(path, "expected flags object")
    if require_all:
        _object(flags, path, _FOOTPRINT_FLAG_KEYS)
    else:
        if not flags:
            _fail(path, "expected at least one footprint flag")
        extra = sorted(set(flags) - set(_FOOTPRINT_FLAG_KEYS))
        if extra:
            _fail(path, f"unknown footprint flags {extra}")
    for key, val in flags.items():
        _bool(val, f"{path}/{key}")


def _validate_footprint_fields_map(fields: Any, path: str) -> None:
    if not isinstance(fields, dict):
        _fail(path, "expected field map object")
    for k, v in fields.items():
        if not isinstance(k, str) or not k:
            _fail(path, "expected non-empty field name")
        if k in _RESERVED_FIELDS:
            _fail(f"{path}/{k}", f"reserved field {k!r} cannot be mutated via footprint_fields")
        _text(v, f"{path}/{k}", empty=True)


def _validate_instantiate_footprint(item: Any, path: str, nets: list[str]) -> None:
    req = ("ref", "value", "fpid", "path", "pretty_dir", "fp_name", "mod_sha256",
           "pos", "rotation", "side", "fields", "flags", "pad_nets")
    opt = ("sheetname", "sheetfile", "pad_pins", "pad_nc_nets")
    _object(item, path, req, opt)
    _text(item["ref"], path + "/ref")
    _text(item["value"], path + "/value", empty=True)
    _text(item["fpid"], path + "/fpid")
    if ":" not in item["fpid"]:
        _fail(path + "/fpid", "expected Library:Footprint")
    _text(item["path"], path + "/path")
    if not item["path"].startswith("/") or len(item["path"]) < 2:
        _fail(path + "/path", "expected canonical KIID_PATH starting with '/'")
    _text(item["pretty_dir"], path + "/pretty_dir")
    _text(item["fp_name"], path + "/fp_name")
    if not _PLAIN_FP_NAME.fullmatch(item["fp_name"]) or item["fp_name"] in (".", ".."):
        _fail(path + "/fp_name", "unsafe footprint template name")
    if item["fpid"].split(":", 1)[1] != item["fp_name"]:
        _fail(path + "/fp_name", "fp_name must match the footprint name part of fpid")
    _sha256(item["mod_sha256"], path + "/mod_sha256")
    _point(item["pos"], path + "/pos")
    _number(item["rotation"], path + "/rotation")
    _choice(item["side"], path + "/side", ("F", "B"))
    _validate_footprint_fields_map(item["fields"], path + "/fields")
    _validate_footprint_flags(item["flags"], path + "/flags", require_all=True)
    if not isinstance(item["pad_nets"], dict):
        _fail(path + "/pad_nets", "expected pad_number -> net mapping")
    for pad_num, net_name in item["pad_nets"].items():
        if not isinstance(pad_num, str) or not pad_num:
            _fail(path + "/pad_nets", "expected non-empty pad number")
        _net(net_name, f"{path}/pad_nets/{pad_num}", nets)
    if "sheetname" in item:
        _text(item["sheetname"], path + "/sheetname", empty=True)
    if "sheetfile" in item:
        _text(item["sheetfile"], path + "/sheetfile", empty=True)
    if "pad_pins" in item:
        if not isinstance(item["pad_pins"], dict):
            _fail(path + "/pad_pins", "expected pad_number -> {function, type} mapping")
        for pad_num, pin_info in item["pad_pins"].items():
            if not isinstance(pad_num, str) or not pad_num:
                _fail(path + "/pad_pins", "expected non-empty pad number")
            _object(pin_info, f"{path}/pad_pins/{pad_num}", ("function", "type"))
            _text(pin_info["function"], f"{path}/pad_pins/{pad_num}/function", empty=True)
            _text(pin_info["type"], f"{path}/pad_pins/{pad_num}/type", empty=True)
    if "pad_nc_nets" in item:  # the net of every copper pad with that number, in the pad order of the template file
        if not isinstance(item["pad_nc_nets"], dict):
            _fail(path + "/pad_nc_nets", "expected pad_number -> [net, ...] mapping")
        for pad_num, net_list in item["pad_nc_nets"].items():
            if not isinstance(pad_num, str) or not pad_num:
                _fail(path + "/pad_nc_nets", "expected non-empty pad number")
            vals = _list(net_list, f"{path}/pad_nc_nets/{pad_num}")
            if not vals:
                _fail(f"{path}/pad_nc_nets/{pad_num}", "expected non-empty list of per-pad NC nets")
            for k, net_name in enumerate(vals):
                _net(net_name, f"{path}/pad_nc_nets/{pad_num}/{k}", nets)


# Operations of kai.pcb-delta/1 and their fields; pcb-edits.md documents each of them.
DELTA_OPERATIONS = {
    "remove": ("id",),
    "instantiate_footprint": ("item",),
    "placement": ("id", "value"),
    "reference_text": ("id", "pos", "rotation"),
    "footprint_value": ("id", "value"),
    "footprint_fields": ("id", "set", "remove"),
    "footprint_flags": ("id", "flags"),
    "footprint_meta": ("id", "sheetname", "sheetfile"),
    "footprint_link": ("id", "path", "sheetname", "sheetfile"),
    "footprint_fpid": ("id", "from_fpid", "fpid", "mod_sha256"),
    "rule_area_translate": ("id", "offset"), "rule_area_replace": ("id", "outline"),
    "pad_net": ("id", "net"), "track_net": ("id", "net"),
    "add_segment": ("item",), "add_via": ("item",), "refill": (),
}


def validate_delta(value: dict, geometry: dict, *, input_hashes: Mapping | None = None,
                   allow_missing_outline: bool = False) -> dict:
    """Validate the whole ordered edit before mutation, including IDs and conflicts.

    Operations: remove, instantiate_footprint, placement, reference_text, footprint_value,
    footprint_fields, footprint_flags, footprint_meta, footprint_link, rule_area_translate,
    rule_area_replace, pad_net, track_net, add_segment, add_via, refill.
    A target can have one operation per property; removal conflicts with every
    edit to that target. Translation and replacement of one area conflict.
    Refill is unique and last. Added item UUIDs are generated by the executor.
    add_segment adds a track: a straight segment or an arc (kind "arc" with its midpoint "mid").
    """
    if isinstance(value, dict) and value.get("schema") == PATCH_SCHEMA:
        from .pcb_patch import compile_delta, validate_patch
        validate_patch(value, geometry, input_hashes=input_hashes)
        compile_delta(value, geometry)
        return value
    if allow_missing_outline:
        validate_geometry(geometry, required_kinds=())
        for i, item in enumerate(geometry["unsupported"]):
            if item["kind"] != "outline":
                _fail(f"/unsupported/{i}", "unsupported required geometry: " + item["reason"])
    else:
        validate_geometry(geometry)
    _object(value, "", ("schema", "input_hashes", "new_nets", "operations"))
    _choice(value["schema"], "/schema", (DELTA_SCHEMA,))
    validate_hashes(value["input_hashes"])
    expected = geometry["provenance"]["input_hashes"] if input_hashes is None else input_hashes
    validate_hashes(dict(expected))
    for source in (expected, geometry["provenance"]["input_hashes"]):
        for key, digest in value["input_hashes"].items():
            actual = source[key]
            if (digest.lower() if digest else None) != (actual.lower() if actual else None):
                _fail("/input_hashes/" + key, "stale input hash")
    nets = list(geometry["nets"])
    for i, net in enumerate(_list(value["new_nets"], "/new_nets")):
        _text(net, f"/new_nets/{i}")
        if net in nets:
            _fail(f"/new_nets/{i}", "net already exists or is declared twice")
        nets.append(net)
    items = {item["id"].lower(): (kind, item) for kind in ("footprints", "pads", "tracks", "vias", "zones")
             for item in geometry[kind]}
    operations = _list(value["operations"], "/operations")
    touched, removed = {}, set()
    linked_paths: set[str] = set()
    allowed = {"remove": ("tracks", "vias", "zones"), "placement": ("footprints",),
               "reference_text": ("footprints",), "footprint_value": ("footprints",),
               "footprint_fields": ("footprints",), "footprint_flags": ("footprints",),
               "footprint_meta": ("footprints",), "footprint_link": ("footprints",),
               "footprint_fpid": ("footprints",),
               "rule_area_translate": ("zones",), "rule_area_replace": ("zones",),
               "pad_net": ("pads",), "track_net": ("tracks",)}
    refill = False
    for i, op in enumerate(operations):
        p = f"/operations/{i}"
        if not isinstance(op, dict) or not isinstance(op.get("op"), str) or op["op"] not in DELTA_OPERATIONS:
            _fail(p + "/op", "unknown or missing operation")
        name = op["op"]
        _object(op, p, ("op",) + DELTA_OPERATIONS[name])
        if refill:
            _fail(p, "refill must be unique and last")
        if name == "refill":
            refill = True
            continue
        if "id" in op:
            _uuid(op["id"], p + "/id")
            uid = op["id"].lower()
            if uid not in items:
                _fail(p + "/id", "missing or ambiguous exact UUID")
            kind, item = items[uid]
            _choice(kind, p + "/id", allowed[name])
            prop = ("rule_area" if name.startswith("rule_area_") else
                    "footprint_meta" if name == "footprint_link" else name)  # both set the sheet fields
            prior = touched.setdefault(uid, set())
            if uid in removed or prop in prior or (name == "remove" and prior):
                _fail(p + "/id", "conflicting operations on item")
            prior.add(prop)
            if name == "remove":
                if kind == "zones" and item["rule_area"]:
                    _fail(p + "/id", "remove accepts copper, not rule areas")
                removed.add(uid)
            elif name == "placement":
                v = op["value"]
                if not isinstance(v, list) or len(v) != 4:
                    _fail(p + "/value", "expected [x_mm, y_mm, rotation_deg, 'F'|'B']")
                for j in range(3):
                    _number(v[j], p + f"/value/{j}")
                _choice(v[3], p + "/value/3", ("F", "B"))
            elif name == "reference_text":
                _point(op["pos"], p + "/pos")
                _number(op["rotation"], p + "/rotation")
            elif name == "footprint_value":
                _text(op["value"], p + "/value", empty=True)
            elif name == "footprint_fields":
                _validate_footprint_fields_map(op["set"], p + "/set")
                rem = _list(op["remove"], p + "/remove")
                seen_rem = set()
                for j, fname in enumerate(rem):
                    _text(fname, f"{p}/remove/{j}")
                    if fname in _MANDATORY_FIELDS:
                        _fail(f"{p}/remove/{j}", f"mandatory field {fname!r} cannot be removed")
                    if fname in seen_rem:
                        _fail(f"{p}/remove/{j}", f"duplicate field removal {fname!r}")
                    seen_rem.add(fname)
                overlap = sorted(set(op["set"]) & seen_rem)
                if overlap:
                    _fail(p, f"fields cannot be both set and removed: {overlap}")
                if not op["set"] and not rem:
                    _fail(p, "footprint_fields requires at least one set or remove entry")
            elif name == "footprint_flags":
                _validate_footprint_flags(op["flags"], p + "/flags", require_all=False)
            elif name in ("footprint_meta", "footprint_link"):
                if name == "footprint_link":
                    _text(op["path"], p + "/path")
                    root, *steps = op["path"].split("/")
                    if root or not steps:
                        _fail(p + "/path", "expected canonical KIID_PATH starting with '/'")
                    for step in steps:
                        _uuid(step, p + "/path")
                    if op["path"].lower() in linked_paths:
                        _fail(p + "/path", f"duplicate KIID_PATH {op['path']!r}")
                    linked_paths.add(op["path"].lower())
                _text(op["sheetname"], p + "/sheetname", empty=True)
                _text(op["sheetfile"], p + "/sheetfile", empty=True)
            elif name == "footprint_fpid":
                _text(op["from_fpid"], p + "/from_fpid")
                _text(op["fpid"], p + "/fpid")
                if ":" not in op["from_fpid"]:
                    _fail(p + "/from_fpid", "expected Library:Footprint")
                if ":" not in op["fpid"]:
                    _fail(p + "/fpid", "expected Library:Footprint")
                if op["from_fpid"] == op["fpid"]:
                    _fail(p + "/fpid", "footprint_fpid requires a different target fpid")
                _sha256(op["mod_sha256"], p + "/mod_sha256")
            elif name.startswith("rule_area_"):
                if not item["rule_area"]:
                    _fail(p + "/id", "zone is not a rule area")
                if name == "rule_area_translate":
                    _point(op["offset"], p + "/offset")
                else:
                    _polygons(op["outline"], p + "/outline")
                    if not op["outline"]:
                        _fail(p + "/outline", "rule area outline cannot be empty")
            else:
                _net(op["net"], p + "/net", nets)
        elif name == "instantiate_footprint":
            _validate_instantiate_footprint(op["item"], p + "/item", nets)
            fp_path = op["item"]["path"].lower()
            if fp_path in linked_paths:
                _fail(p + "/item/path", f"duplicate instantiate_footprint KIID_PATH {op['item']['path']!r}")
            linked_paths.add(fp_path)
        elif name == "add_segment":
            _track(op["item"], p + "/item", geometry["layers"], nets, identity=False)
        elif name == "add_via":
            _via(op["item"], p + "/item", geometry["layers"], nets, identity=False)
    return value
