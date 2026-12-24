"""kai.route-jobs/1, /2 and kai.route-policy/1: routing jobs and board policy (JSON only).

kai.route-jobs/2 has the same jobs and bindings as /1 and requires "orders":
one or two explicitly declared complete permutations of all job IDs. No order
is generated. Only a constrained-grid no_path/no_endpoint permits the second
order; each attempt discards all earlier tentative copper. /1 remains once in
declared job order, including its diagnostic continuation after failed jobs.

Job file, kai.route-jobs/1 (mm, KiCad's board frame: x right, y down):
  {"schema": "kai.route-jobs/1", "units": "mm",
   "input_hashes": {"board", "project", "rules"},  SHA-256 of work/'s PCB, .kicad_pro, .kicad_dru (null: absent)
   "policy_sha256": hex,                            policy_sha256() of the run's routing policy
   "sensitive": [GROUP, ...],                       optional: groups added to the policy's for every job
   "jobs": [JOB, ...]}                              routed once each, in this order
  JOB = {"id": label, "net": name, "start": END, "goal": END,
         "region": [x0, y0, x1, y1],                the job's grid covers this box
         "grid": {"pitch": mm, "origin": [x, y]},   origin optional (default region corner); both whole nm
         "layers": [copper layer, ...],             routing layers, in board stack order
         "width": mm,                               optional: default the net's netclass track width
         "via": null | {"diameter", "drill", "layers": [first, last], "max": n},
                                                    diameter/drill optional (netclass); span in stack order;
                                                    max: the most vias the job's path may use
         "keepouts": [{"layers", "polygon": {"outer", "holes"}, "vias": bool}],
                                                    no track copper inside; vias: no via copper either
         "costs": COSTS,
         "remove": [uuid]}                          tracks/vias of its net the candidate removes (rip-up);
                                                    nothing else is ever removed
  END = {"item": uuid} | {"pad": {"ref", "number"}}, optional "exit": [direction]; the path starts (goal: ends)
        inside that pad, track or via's copper on a job layer; exit limits the direction of the move leaving
        it (goal: arriving opposite to it). Directions: E NE N NW W SW S SE (N is -y).
  COSTS = {"via": mm, "bend_45" / "bend_90" / "bend_135": mm or null (forbidden),
           "layers": {layer: extra cost per mm}, "areas": [{"layers", "polygon", "per_mm"}]}; every number >= 0.
  GROUP = {"id": label, "nets": [net, ...], "reference_nets": [net, ...]}   reference nets: none of its nets
  Every field except sensitive, width, via, keepouts, costs, remove and an endpoint's exit is required;
  unknown fields, non-finite numbers and duplicate ids are refused.

Policy, kai.route-policy/1, the "routing" key of the run's profile (absent: the empty policy). Reusable board
policy every job obeys; a job file may tighten it, never weaken it:
  {"schema": "kai.route-policy/1",
   "via_in_pad": bool,                          vias may overlap pads of their own net (default false)
   "keepouts": [{"id", "layers", "polygon", "vias"}],
   "costs": COSTS,                              defaults a job's costs replace; a bend the policy forbids
                                                (null) stays forbidden
   "sensitive": [GROUP, ...],
   "ground_returns": QUERIES,                   optional: ground returns acceptance keeps from getting worse
   "rails": RAILS}                              optional: rails acceptance reports at sensitive crossings
  QUERIES is a P7 query spec in the format of `kai pcb geodesic --queries` (kailib.pcb_geodesic), checked by
  P7's own validator: its form here, its layers and net against the board when acceptance (kailib.
  pcb_route_checks) runs it on the registered native geodesic kernel. RAILS is a P6 rails spec in the format of
  `kai pcb rails --spec` (kailib.pcb_sensitive): exactly its fields here, the rest by P6's validator against the
  board; rails are reported, never judged. Both select "fills": "refilled", the zones as KiCad refills them,
  which is what the acceptance gate's DRC judges (a routed candidate keeps its start's saved fills).
Sensitive groups (e.g. a USB pair, an RF feed): routed copper (tracks and vias) makes no crossing, an overlap
with positive area between the projection of the group's copper (its nets' pads, tracks, arcs, vias, copper
graphics and zone fills, and copper earlier jobs routed for them) on any other copper layer and the copper of
a net that is neither one of the group's nets nor one of its reference nets, in both layer directions: a job
on such a net keeps its copper off the group's projection, and a job on a group net keeps its copper off every
such net's copper (of every kind, the no-net "" included) on the other copper layers. On the same layer only
the board's clearance rules apply. Reference nets (e.g. GND, whose pours are a USB pair's reference) are
exempt: their copper does not interrupt the reference. Automated routing so creates no new crossings of a
declared group; acceptance (packet C) enforces the same independently. A job file can add groups
(sensitive_groups() gives the union a job set obeys), never remove, redefine or narrow the policy's; its groups
may name as reference only nets the policy declares as reference nets. The style angle of the run
(kailib.style) is part of the policy: 90 allows only orthogonal moves.

resolve() binds a job file to the run: hashes, policy hash, selectors to exact UUIDs, items and nets on the
board (sensitive group nets included); its output is the resolved job file stored with the candidate, itself
a valid job file whose endpoints are exact UUIDs and whose optional fields are explicit. Rule-derived floors
(track width, via size, unmodelled DRC rules) are checked by kailib.pcb_route before any routing.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re

from shapely.geometry import Polygon

from .core import LABEL_RE
from .pcb_build import resolve_id
from .pcb_contract import ContractError, _at, _ring, _uuid, validate_hashes

JOBS_SCHEMA = "kai.route-jobs/1"
ORDERED_JOBS_SCHEMA = "kai.route-jobs/2"
POLICY_SCHEMA = "kai.route-policy/1"
DIRECTIONS = ("E", "NE", "N", "NW", "W", "SW", "S", "SE")  # pcb_route_native's order: index = direction
BENDS = ("bend_45", "bend_90", "bend_135")
MAX_COORD = 2147.483647  # KiCad's 32-bit nanometre range, mm
DEFAULT_COSTS = {"via": 1.0, "bend_45": 0.05, "bend_90": 0.2, "bend_135": None, "layers": {}, "areas": []}
EMPTY_POLICY = {"schema": POLICY_SCHEMA, "via_in_pad": False, "keepouts": [], "costs": DEFAULT_COSTS,
                "sensitive": []}


def _fail(path, reason):
    raise ContractError(path, reason)


def _object(value, path, required, optional=()):
    if not isinstance(value, dict):
        _fail(path, "expected object")
    for key in required:
        if key not in value:
            _fail(_at(path, key), "required field missing")
    for key in value:
        if key not in required and key not in optional:
            _fail(_at(path, key), "unknown field")
    return value


def _list(value, path, *, nonempty=False):
    if not isinstance(value, list) or (nonempty and not value):
        _fail(path, "expected nonempty array" if nonempty else "expected array")
    return value


def _number(value, path, *, minimum=None, positive=False, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _fail(path, "expected finite number")
    if positive and value <= 0:
        _fail(path, "expected positive number")
    if minimum is not None and value < minimum:
        _fail(path, f"must be >= {minimum}")
    if maximum is not None and value > maximum:
        _fail(path, f"must be <= {maximum}")
    return value


def _text(value, path):
    if not isinstance(value, str) or not value:
        _fail(path, "expected nonempty string")
    return value


def _label(value, path):
    if not isinstance(value, str) or not LABEL_RE.fullmatch(value):
        _fail(path, f"expected a label matching {LABEL_RE.pattern}")
    return value


def _point(value, path):
    if not isinstance(value, list) or len(value) != 2:
        _fail(path, "expected [x, y]")
    for i, n in enumerate(value):
        _number(n, _at(path, i), minimum=-MAX_COORD, maximum=MAX_COORD)
    return value


def _names(value, path, *, nonempty=True, choices=None):
    items = _list(value, path, nonempty=nonempty)
    for i, name in enumerate(items):
        _text(name, _at(path, i))
        if choices is not None and name not in choices:
            _fail(_at(path, i), f"expected one of {list(choices)}")
    if len(set(items)) != len(items):
        _fail(path, "duplicate entry")
    return items


def _layers(value, path, layers=None):
    """Copper layer names; with the board's stack, enabled ones in stack order."""
    items = _names(value, path)
    for i, name in enumerate(items):
        if not re.fullmatch(r"(F|B|In[1-9][0-9]*)\.Cu", name):
            _fail(_at(path, i), "expected a copper layer name")
    if layers is not None:
        for i, name in enumerate(items):
            if name not in layers:
                _fail(_at(path, i), "layer is not an enabled copper layer of the board")
        if [layers.index(n) for n in items] != sorted(layers.index(n) for n in items):
            _fail(path, "layers must be in board stack order")
    return items


def _polygon(value, path):
    """One polygon {outer, holes}: P1's ring rules (simple, closed implicitly), within KiCad's range."""
    _object(value, path, ("outer", "holes"))
    rings = [(path + "/outer", value["outer"])]
    rings += [(f"{path}/holes/{k}", hole) for k, hole in enumerate(_list(value["holes"], path + "/holes"))]
    for p, ring in rings:
        _ring(ring, p)
        for j, point in enumerate(ring):
            _point(point, f"{p}/{j}")
    if not Polygon(value["outer"], value["holes"]).is_valid:
        _fail(path, "holes must lie inside the outline without overlapping")
    return value


def _sha(value, path):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        _fail(path, "expected lowercase SHA-256 hex digest")
    return value


def _costs(value, path, *, partial):
    """COSTS; partial: a job's costs (any subset of the keys)."""
    keys = ("via", *BENDS, "layers", "areas")
    _object(value, path, () if partial else keys, keys)
    if "via" in value:
        _number(value["via"], path + "/via", minimum=0)
    for key in BENDS:
        if key in value and value[key] is not None:
            _number(value[key], f"{path}/{key}", minimum=0)
    if "layers" in value:
        layers = value["layers"]
        if not isinstance(layers, dict):
            _fail(path + "/layers", "expected layer -> extra cost per mm")
        _layers(list(layers), path + "/layers") if layers else None
        for name, extra in layers.items():
            _number(extra, _at(path + "/layers", name), minimum=0)
    for i, area in enumerate(_list(value.get("areas", []), path + "/areas")):
        p = f"{path}/areas/{i}"
        _object(area, p, ("layers", "polygon", "per_mm"))
        _layers(area["layers"], p + "/layers")
        _polygon(area["polygon"], p + "/polygon")
        _number(area["per_mm"], p + "/per_mm", minimum=0)
    return value


def _keepout(value, path, *, named):
    _object(value, path, ("id", "layers", "polygon", "vias") if named else ("layers", "polygon", "vias"))
    if named:
        _label(value["id"], path + "/id")
    _layers(value["layers"], path + "/layers")
    _polygon(value["polygon"], path + "/polygon")
    if not isinstance(value["vias"], bool):
        _fail(path + "/vias", "expected boolean")
    return value


def _unique_ids(items, path, seen):
    for i, item in enumerate(items):
        if item["id"] in seen:
            _fail(f"{path}/{i}/id", "duplicate id")
        seen.add(item["id"])


def octilinear(a, b):
    """Index of the direction from point a to point b when it is one of the eight, else None."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    if (dx, dy) == (0, 0) or not (dx == 0 or dy == 0 or abs(dx) == abs(dy)):
        return None
    sx, sy = (dx > 0) - (dx < 0), (dy > 0) - (dy < 0)
    return {(1, 0): 0, (1, -1): 1, (0, -1): 2, (-1, -1): 3, (-1, 0): 4, (-1, 1): 5, (0, 1): 6, (1, 1): 7}[(sx, sy)]


def _groups(value, path, seen):
    """Sensitive groups [{id, nets, reference_nets}]: ids unique among `seen` too (updated); a group's
    reference nets are none of its own nets."""
    for i, group in enumerate(_list(value, path)):
        p = f"{path}/{i}"
        _object(group, p, ("id", "nets", "reference_nets"))
        _label(group["id"], p + "/id")
        nets = _names(group["nets"], p + "/nets")
        for k, net in enumerate(_names(group["reference_nets"], p + "/reference_nets", nonempty=False)):
            if net in nets:
                _fail(f"{p}/reference_nets/{k}", "a group's net cannot be its own reference")
    _unique_ids(value, path, seen)
    return value


def _refilled(value, path):
    if value["fills"] != "refilled":
        _fail(path + "/fills", "acceptance judges zones as KiCad refills them (as its DRC does): expected refilled")


def _ground_returns(value, path):
    """QUERIES (module docstring) through P7's own validator; the board's layers and nets are checked by P7 when
    acceptance runs the queries, so here the legacy models' outer layers and the spec's own net stand in."""
    from .pcb_geodesic import _validate_spec
    net = value.get("net") if isinstance(value, dict) else None
    board = {"layers": ["F.Cu", "B.Cu"], "nets": [net] if isinstance(net, str) else [],
             "provenance": {"fill_mode": "both"}}
    try:
        _validate_spec(value, board)
    except ContractError as exc:
        _fail(path + exc.path, exc.reason)
    _refilled(value, path)


def _rails(value, path):
    from .pcb_sensitive import RAIL_FIELDS
    _object(value, path, RAIL_FIELDS)
    _refilled(value, path)


def validate_policy(value: dict) -> dict:
    """Validate a kai.route-policy/1 object (module docstring); returns it unchanged or raises ContractError."""
    path = "/policy"
    _object(value, path, ("schema", "via_in_pad", "keepouts", "costs", "sensitive"), ("ground_returns", "rails"))
    if value["schema"] != POLICY_SCHEMA:
        _fail(path + "/schema", f"expected {POLICY_SCHEMA}")
    if not isinstance(value["via_in_pad"], bool):
        _fail(path + "/via_in_pad", "expected boolean")
    for i, keepout in enumerate(_list(value["keepouts"], path + "/keepouts")):
        _keepout(keepout, f"{path}/keepouts/{i}", named=True)
    _unique_ids(value["keepouts"], path + "/keepouts", set())
    _costs(value["costs"], path + "/costs", partial=False)
    _groups(value["sensitive"], path + "/sensitive", set())
    if "ground_returns" in value:
        _ground_returns(value["ground_returns"], path + "/ground_returns")
    if "rails" in value:
        _rails(value["rails"], path + "/rails")
    return value


def sensitive_groups(effective: dict, doc: dict) -> list:
    """Every sensitive group a job file's jobs obey: the policy's, then those the (resolved) file adds."""
    return copy.deepcopy(effective["policy"]["sensitive"] + doc.get("sensitive", []))


def effective_policy(profile: dict, style: dict | None) -> dict:
    """The routing policy a run's jobs obey: its profile's "routing" (validated; the empty policy when it has
    none) and the style angle of the run (kailib.style, None without a style). Raises ContractError."""
    routing = (profile or {}).get("routing")
    policy = copy.deepcopy(EMPTY_POLICY if routing is None else routing)
    validate_policy(policy)
    return {"policy": policy, "style_angle": None if style is None else style["angle"]}


def policy_sha256(effective: dict) -> str:
    """SHA-256 a job file binds to (policy_sha256): canonical JSON of effective_policy()'s result."""
    return hashlib.sha256(canonical(effective).encode("utf-8")).hexdigest()


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


JOB_REQUIRED = ("id", "net", "start", "goal", "region", "grid", "layers")
JOB_OPTIONAL = ("width", "via", "keepouts", "costs", "remove")


def whole_nm(value) -> bool:
    return abs(value * 1e6 - round(value * 1e6)) <= 1e-6


def _endpoint(value, path):
    if not isinstance(value, dict):
        _fail(path, "expected object")
    kinds = [k for k in ("item", "pad") if k in value]
    if len(kinds) != 1:
        _fail(path, "expected exactly one selector: item (exact UUID) or pad ({ref, number})")
    _object(value, path, kinds, ("exit",))
    if kinds == ["item"]:
        _uuid(value["item"], path + "/item")
    else:
        _object(value["pad"], path + "/pad", ("ref", "number"))
        _text(value["pad"]["ref"], path + "/pad/ref")
        if not isinstance(value["pad"]["number"], str):
            _fail(path + "/pad/number", "expected string")
    if "exit" in value:
        _names(value["exit"], path + "/exit", choices=DIRECTIONS)
    return value


def validate_jobs(value: dict) -> dict:
    """Validate either version's form (module docstring); returns it unchanged."""
    ordered = isinstance(value, dict) and value.get("schema") == ORDERED_JOBS_SCHEMA
    _object(value, "", ("schema", "units", "input_hashes", "policy_sha256", "jobs") +
            (("orders",) if ordered else ()), ("sensitive",))
    if value["schema"] not in (JOBS_SCHEMA, ORDERED_JOBS_SCHEMA):
        _fail("/schema", f"expected {JOBS_SCHEMA} or {ORDERED_JOBS_SCHEMA}")
    if value["units"] != "mm":
        _fail("/units", "expected mm")
    validate_hashes(value["input_hashes"])
    _sha(value["policy_sha256"], "/policy_sha256")
    _groups(value.get("sensitive", []), "/sensitive", set())
    ids, removed = set(), set()
    for i, job in enumerate(_list(value["jobs"], "/jobs", nonempty=True)):
        p = f"/jobs/{i}"
        _object(job, p, JOB_REQUIRED, JOB_OPTIONAL)
        if _label(job["id"], p + "/id") in ids:
            _fail(p + "/id", "duplicate job id")
        ids.add(job["id"])
        _text(job["net"], p + "/net")
        _endpoint(job["start"], p + "/start")
        _endpoint(job["goal"], p + "/goal")
        region = _list(job["region"], p + "/region")
        if len(region) != 4:
            _fail(p + "/region", "expected [x0, y0, x1, y1]")
        for k, n in enumerate(region):
            _number(n, f"{p}/region/{k}", minimum=-MAX_COORD, maximum=MAX_COORD)
        if not (region[0] < region[2] and region[1] < region[3]):
            _fail(p + "/region", "expected x0 < x1 and y0 < y1")
        _object(job["grid"], p + "/grid", ("pitch",), ("origin",))
        pitch = _number(job["grid"]["pitch"], p + "/grid/pitch", minimum=0.001, maximum=10)
        if not whole_nm(pitch):
            _fail(p + "/grid/pitch", "expected a whole number of nanometres")
        if "origin" in job["grid"]:
            if not all(whole_nm(n) for n in _point(job["grid"]["origin"], p + "/grid/origin")):
                _fail(p + "/grid/origin", "expected whole nanometres")
        _layers(job["layers"], p + "/layers")
        if "width" in job:
            _number(job["width"], p + "/width", positive=True)
        via = job.get("via")
        if via is not None:
            _object(via, p + "/via", ("layers", "max"), ("diameter", "drill"))
            for key in ("diameter", "drill"):
                if key in via:
                    _number(via[key], f"{p}/via/{key}", positive=True)
            if len(_layers(via["layers"], p + "/via/layers")) != 2:
                _fail(p + "/via/layers", "expected the span's first and last copper layer")
            if isinstance(via["max"], bool) or not isinstance(via["max"], int) or via["max"] < 1:
                _fail(p + "/via/max", "expected an integer >= 1")
        for k, keepout in enumerate(_list(job.get("keepouts", []), p + "/keepouts")):
            _keepout(keepout, f"{p}/keepouts/{k}", named=False)
        if "costs" in job:
            _costs(job["costs"], p + "/costs", partial=True)
        for k, uid in enumerate(_list(job.get("remove", []), p + "/remove")):
            _uuid(uid, f"{p}/remove/{k}")
            if uid.lower() in removed:
                _fail(f"{p}/remove/{k}", "copper listed for removal twice")
            removed.add(uid.lower())
    if ordered:
        orders = _list(value["orders"], "/orders", nonempty=True)
        if len(orders) > 2:
            _fail("/orders", "at most two complete orders (initial plus one alternative)")
        for i, order in enumerate(orders):
            names = _names(order, f"/orders/{i}")
            if len(names) != len(ids) or set(names) != ids:
                _fail(f"/orders/{i}", "expected every job ID exactly once, with no unknown IDs")
    return value


def _nm(value) -> float:
    return round(value * 1e6) / 1e6


def _resolve_endpoint(end, path, geometry, items, job):
    """{"item": uuid, "exit": [...]} of an endpoint: a pad, track or via of the job's net with copper on a job
    layer."""
    if "pad" in end:
        try:
            uid = resolve_id(geometry, end["pad"]["ref"], end["pad"]["number"])
        except ContractError as exc:
            _fail(path + "/pad" + exc.path, exc.reason)
    else:
        uid = end["item"]
    kind, item = items.get(uid.lower(), (None, None))
    if kind not in ("pads", "tracks", "vias"):
        _fail(path, "endpoint must be an existing pad, track or via (exact UUID)")
    if item["net"] != job["net"]:
        _fail(path, f"endpoint is on net {item['net']!r}, not the job's net")
    layers = [item["layer"]] if kind == "tracks" else [l for l in item["layers"] if item["copper"].get(l)]
    if not set(layers) & set(job["layers"]):
        _fail(path, "endpoint has no copper on the job's layers")
    return {"item": item["id"], "exit": list(end.get("exit", DIRECTIONS))}


def resolve(doc: dict, *, geometry: dict, effective: dict, input_hashes: dict, netclasses: dict) -> dict:
    """Bind a job file to the run; return the resolved job file (module docstring). Raises ContractError.

    geometry: P2 canonical geometry of work/'s PCB; input_hashes: work/'s current board/project/rules hashes;
    effective: effective_policy() of the run; netclasses: net -> {"track_width", "via_diameter", "via_drill"}
    (mm or None), KiCad's effective netclass of each net, for omitted widths and via sizes.
    """
    validate_jobs(doc)
    validate_hashes(input_hashes)
    for role in ("board", "project", "rules"):
        claim, actual = doc["input_hashes"][role], input_hashes[role]
        if (claim.lower() if claim else None) != (actual.lower() if actual else None):
            _fail("/input_hashes/" + role, f"stale input hash: work/ has {actual}")
    current = policy_sha256(effective)
    if doc["policy_sha256"] != current:
        _fail("/policy_sha256", f"stale policy hash: the run's routing policy hashes to {current}")
    policy = effective["policy"]
    items = {i["id"].lower(): (kind, i) for kind in ("pads", "tracks", "vias", "zones") for i in geometry[kind]}
    # A misspelt sensitive net would silently protect nothing: every group net must be a net of the board.
    for where, groups in (("/policy/sensitive", policy["sensitive"]), ("/sensitive", doc.get("sensitive", []))):
        for i, group in enumerate(groups):
            for key in ("nets", "reference_nets"):
                for k, net in enumerate(group[key]):
                    if not net or net not in geometry["nets"]:
                        _fail(f"{where}/{i}/{key}/{k}", "unknown net (or the unconnected net)")
    _unique_ids(doc.get("sensitive", []), "/sensitive", {g["id"] for g in policy["sensitive"]})
    references = {net for group in policy["sensitive"] for net in group["reference_nets"]}
    for i, group in enumerate(doc.get("sensitive", [])):
        for k, net in enumerate(group["reference_nets"]):
            if net not in references:
                _fail(f"/sensitive/{i}/reference_nets/{k}",
                      "a job file can exempt only nets the policy declares as reference nets")
    removed = {uid.lower(): i for i, job in enumerate(doc["jobs"]) for uid in job.get("remove", [])}
    jobs = []
    for i, job in enumerate(doc["jobs"]):
        p = f"/jobs/{i}"
        if job["net"] not in geometry["nets"] or not job["net"]:
            _fail(p + "/net", "unknown net (or the unconnected net)")
        _layers(job["layers"], p + "/layers", geometry["layers"])
        out = {"id": job["id"], "net": job["net"]}
        for key in ("start", "goal"):
            out[key] = _resolve_endpoint(job[key], f"{p}/{key}", geometry, items, job)
            if out[key]["item"].lower() in removed:
                _fail(f"{p}/{key}", "endpoint is copper a job removes")
        if out["start"]["item"] == out["goal"]["item"]:
            _fail(p + "/goal", "start and goal are the same item")
        region = job["region"]
        origin = job["grid"].get("origin", [_nm(region[0]), _nm(region[1])])
        out.update(region=list(region), grid={"pitch": job["grid"]["pitch"], "origin": list(origin)},
                   layers=list(job["layers"]))
        defaults = netclasses.get(job["net"]) or {}
        width = job.get("width", defaults.get("track_width"))
        if width is None:
            _fail(p + "/width", "no width given and the net's netclass defines none")
        out["width"] = width
        via = job.get("via")
        if via is not None:
            first, last = via["layers"]
            if first not in job["layers"] or last not in job["layers"]:
                _fail(p + "/via/layers", "a via connects two of the job's layers")
            _layers(via["layers"], p + "/via/layers", geometry["layers"])
            size = {key: via.get(key, defaults.get("via_" + key)) for key in ("diameter", "drill")}
            for key, value in size.items():
                if value is None:
                    _fail(f"{p}/via/{key}", "no value given and the net's netclass defines none")
            if size["drill"] >= size["diameter"]:
                _fail(p + "/via/drill", "drill must be smaller than the via diameter")
            via = {**size, "layers": [first, last], "max": via["max"]}
        out["via"] = via
        out["keepouts"] = copy.deepcopy(job.get("keepouts", []))
        costs = copy.deepcopy(policy["costs"])
        for key, value in job.get("costs", {}).items():
            if key in BENDS and costs[key] is None and value is not None:
                _fail(f"{p}/costs/{key}", "the policy forbids this bend; a job cannot allow it")
            costs[key] = copy.deepcopy(value)
        out["costs"] = costs
        for k, uid in enumerate(job.get("remove", [])):
            kind, item = items.get(uid.lower(), (None, None))
            if kind not in ("tracks", "vias"):
                _fail(f"{p}/remove/{k}", "removable copper is an existing track or via (exact UUID)")
            if item["net"] != job["net"]:
                _fail(f"{p}/remove/{k}", f"copper of net {item['net']!r}, not the job's net")
            if item["locked"]:
                _fail(f"{p}/remove/{k}", "locked copper is never removed")
        out["remove"] = [items[uid.lower()][1]["id"] for uid in job.get("remove", [])]
        jobs.append(out)
    return {"schema": doc["schema"], "units": "mm",
            "input_hashes": {role: input_hashes[role] and input_hashes[role].lower()
                             for role in ("board", "project", "rules")},
            "policy_sha256": current, "sensitive": copy.deepcopy(doc.get("sensitive", [])), "jobs": jobs,
            **({"orders": copy.deepcopy(doc["orders"])} if doc["schema"] == ORDERED_JOBS_SCHEMA else {})}
