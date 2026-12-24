"""kai advisory: check the pinned analyzer's placement and routing claims against kai geometry of the same board.

kicad-happy's findings are heuristics: a keepout (KO-001) is its bounding box, the front and back courtyards of a part
(PM-001) are one shape, two shapes of one pad (RT-001) are an unrouted net. This joins those three rules to
kai.pcb-geometry/1 of the board revision the analyzer read and labels each finding:

  confirmed     the geometry shows what the finding states;
  contradicted  the geometry refutes that one statement, for every object it can mean;
  unresolved    no unique object, unsupported geometry, a distance within the margin (twice the extraction
                tolerance), an unknown analyzer version, or KiCad's strict DRC reports a matching violation;
  open          every other rule (plane splits, return paths, widths, test points, ...): not judged here.

Only `contradicted` closes anything, and only the stated claim: it never says the board is fine. The three rules are
also run over the whole board, because the analyzer skips pairs on opposite sides and cuts its lists without saying
so; what only kai finds is listed under kai_only. Nothing here changes a gate, DRC, final or raw analyzer output.
"""
from __future__ import annotations

import hashlib
import math
from collections import Counter, defaultdict
from pathlib import Path

from . import core
from .dispositions import digest
from .pcb_contract import ContractError
from .run import Run

SCHEMA = "kai.advisory/1"
LABELS = ("confirmed", "contradicted", "unresolved", "open")
CHECKED = {"KO-001": "items_not_allowed", "PM-001": "courtyards_overlap", "RT-001": "unconnected_items"}
SOURCES = ("schematic", "pcb", "cross")
# analyze_pcb.py of kicad-happy v2.3.2 (2fd9aa0): the rules above and its silent list caps were read there.
ANALYZER_SHA256 = "943ae5f9c2db2f394b3965d13f68ae0e9e2f246c7773a725f9b9aa6116f878cd"
CAPS = {"KO-001": 50, "PM-001": 50, "PM-002": 20, "BV-001": 50}
_REQUIRED = {"KO-001": {"vias", "footprints"}, "PM-001": {"footprints"},
             "RT-001": {"pads", "tracks", "vias", "copper_graphics"}}
NOTE = ("a contradicted finding refutes that one statement, not the concern behind it; confirmed, unresolved and "
        "open findings need a person")


def analyzer_digest() -> str | None:
    """Identity of the installed board analyzer, whatever line endings its checkout has."""
    path = core.HAPPY_SCRIPTS / "analyze_pcb.py"
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() if path.is_file() else None


def _place(a, b, **on) -> dict:
    """Where two shapes meet: the bounds of their overlap, or the nearest points of the gap between them."""
    from shapely.ops import nearest_points
    both = a.intersection(b)
    if both.area > 0:
        return {**on, "bounds": [round(v, 4) for v in both.bounds]}
    return {**on, "nearest": [[round(p.x, 4), round(p.y, 4)] for p in nearest_points(a, b)]}


class _Board:
    """The parts of a canonical geometry the three rules need, as shapely shapes."""

    def __init__(self, geometry: dict, records: dict):
        from shapely import union_all
        from .pcb_query import polygons
        self.g, self.margin = geometry, 2 * geometry["provenance"]["tolerance"]
        self.footprints = {f["id"].lower(): f for f in geometry["footprints"]}
        self.refs = defaultdict(list)
        for uid, f in self.footprints.items():
            self.refs[f["ref"]].append(uid)
        self.yards = {uid: {face[0]: union_all(polygons(p)) for face, p in f["courtyards"].items() if p}
                      for uid, f in self.footprints.items()}
        self.areas = {z["id"].lower(): (z, union_all(polygons(z["outline"])))
                      for z in geometry["zones"] if z["rule_area"]}
        self.pads = defaultdict(list)
        for kind in ("pads", "non_copper_pads"):
            for p in geometry.get(kind, []):
                self.pads[p["net"]].append(p)
        self.routed = {i["net"] for kind in ("tracks", "vias", "copper_graphics") for i in geometry.get(kind, [])}
        self.routed |= {z["net"] for z in geometry["zones"] if not z["rule_area"]}
        self.unsupported = {u["kind"] for u in geometry["unsupported"]}
        # Geometry that could not be read is laid at the door of its part or area, else of every one.
        self.bad_yards, self.bad_areas = set(), set()
        for u in geometry["unsupported"]:
            rec = records.get((u["id"] or "").lower())
            if u["kind"] == "courtyards":
                owner = rec and (rec["uuid"] if rec["type"] == "footprint" else rec.get("footprint", {}).get("uuid"))
                self.bad_yards |= {owner} if owner else set(self.footprints)
            elif u["kind"] == "zones":
                self.bad_areas.add(rec["name"][0] if rec and rec.get("name") else "")

    def _overlap(self, a, b) -> str:
        """hit | clear | near of two shapes; closer than the margin, or overlapping by less, is near."""
        if a.distance(b) > self.margin:
            return "clear"
        core_ = a.buffer(-self.margin / 2).intersection(b.buffer(-self.margin / 2))
        return "hit" if core_.area > 0 else "near"

    def via_in_area(self, via: dict, uid: str) -> tuple[str, str, dict]:
        from shapely.geometry import Point
        area, shape = self.areas[uid]
        if not area["rules"]["vias"]:
            return "clear", "the area permits vias", {}
        if not set(via["layers"]) & set(area["layers"]):
            return "clear", "the via has no copper layer of the area", {}
        reach = max([via["diameter"] / 2, *(math.dist(via["pos"], p) for polys in via["copper"].values()
                                            for poly in polys for p in poly["outer"])])
        centre = Point(via["pos"])
        gap = shape.distance(centre) - reach
        state = "clear" if gap > self.margin else "hit" if gap < -self.margin else "near"
        return state, f"{gap:.4f} mm from via copper to the area", {
            "gap_mm": round(gap, 6), "at": [_place(centre.buffer(reach, quad_segs=32), shape)]}

    def part_in_area(self, part: str, uid: str) -> tuple[str, str, dict]:
        area, shape = self.areas[uid]
        if not area["rules"]["footprints"]:
            return "clear", "the area permits footprints", {}
        if (area["footprint"] or "").lower() == part:
            return "clear", "the area belongs to that footprint", {}
        yards = {f: yard for f, yard in self.yards[part].items() if f"{f}.Cu" in area["layers"]}
        found = {f: self._overlap(yard, shape) for f, yard in yards.items()}

        def at(state):
            return [_place(yards[f], shape, layer=f"{f}.CrtYd") for f, s in found.items() if s == state]
        if part not in self.bad_yards and (hits := at("hit")):
            return "hit", "the courtyard reaches into an area that forbids footprints", {"at": hits}
        return ("near", "the area forbids footprints and the courtyard does not settle it",
                {"touches": "near" in found.values(), "at": at("near")})

    def yards_overlap(self, a: str, b: str) -> tuple[str, str, dict]:
        if a in self.bad_yards or b in self.bad_yards or not self.yards[a] or not self.yards[b]:
            return "near", "a courtyard is missing or unsupported", {}
        faces = sorted(set(self.yards[a]) & set(self.yards[b]))
        states = {f: self._overlap(self.yards[a][f], self.yards[b][f]) for f in faces}

        def at(faces):
            return [_place(self.yards[a][f], self.yards[b][f], layer=f"{f}.CrtYd") for f in faces]
        if hits := [f for f in faces if states[f] == "hit"]:
            areas = {f"{f}.CrtYd": round(self.yards[a][f].intersection(self.yards[b][f]).area, 4) for f in hits}
            return "hit", "overlap on " + ", ".join(f"{k} {v:g} mm2" for k, v in areas.items()), {
                "overlap_mm2": areas, "at": at(hits)}
        if near := [f for f in faces if states[f] == "near"]:
            return "near", "the courtyards touch within the margin", {"at": at(near)}
        gaps = {f"{f}.CrtYd": round(self.yards[a][f].distance(self.yards[b][f]), 4) for f in faces}
        return "clear", ("apart on " + ", ".join(f"{k} by {v:g} mm" for k, v in gaps.items()) if gaps
                         else "no courtyard on a common face"), {"gap_mm": gaps, "at": at(faces)}

    def unrouted(self, net: str) -> tuple[str, str, dict]:
        """_unrouted, with the bounds of the pads' copper."""
        from shapely import union_all
        from .pcb_query import polygons
        state, reason, witness = self._unrouted(net)
        copper = union_all([s for p in self.pads[net] for rings in p["copper"].values() for s in polygons(rings)])
        return state, reason, witness if copper.is_empty else {
            **witness, "at": [{"bounds": [round(v, 4) for v in copper.bounds]}]}

    def _unrouted(self, net: str) -> tuple[str, str, dict]:
        from shapely import union_all
        from .pcb_query import polygons
        pads = self.pads[net]
        if net in self.routed:
            return "near", "the net has tracks, vias, zones or copper graphics", {}
        if any("technical_layers" in p for p in pads):
            return "near", "a pad of the net has no copper", {}
        if len({(p["footprint"], p["number"]) for p in pads}) > 1 or not pads[0]["number"]:
            return "hit", f"{len(pads)} pads and no copper between them", {}
        touching = False
        for layer in self.g["layers"]:
            shapes = [union_all(polygons(p["copper"].get(layer, []))) for p in pads]
            if (not any(s.is_empty for s in shapes)
                    and union_all([s.buffer(-self.margin / 2) for s in shapes]).geom_type == "Polygon"):
                return "clear", f"the shapes of one pad are one piece of copper on {layer}", {"layer": layer}
            touching |= any(not a.is_empty and not b.is_empty and a.distance(b) <= self.margin
                            for i, a in enumerate(shapes) for b in shapes[i + 1:])
        return (("near", "shapes of one pad touch within the margin", {}) if touching
                else ("hit", "shapes of one pad with no copper between them", {}))


_STATES = {"hit": "confirmed", "clear": "contradicted", "near": "unresolved"}


def _settle(cases: list) -> tuple:
    """(label, reason, witness, objects) over every object pair a finding can mean: [(objects, state, reason,
    witness)]. A claim is contradicted only when all of them are clear, and confirmed only when it can mean one."""
    if not cases:
        return "unresolved", "no such object on the board", {}, []
    objects = sorted({u for case in cases for u in case[0]})
    if all(case[1] == "clear" for case in cases):
        return "contradicted", "; ".join(dict.fromkeys(c[2] for c in cases)), cases[0][3] if len(cases) == 1 else {
            "candidates": len(cases)}, objects
    if len(cases) == 1:
        return _STATES[cases[0][1]], cases[0][2], cases[0][3], objects
    places = [p for case in cases if case[1] != "clear" for p in case[3].get("at", ())]
    return ("unresolved", f"{len(cases)} objects match and not all are clear",
            {"candidates": len(cases), "at": places}, objects)


def _keepout(board: _Board, f: dict) -> tuple:
    name = f["keepout_name"] or ""
    names = {name, ""} if name == "unnamed" else {name}  # the analyzer's word for an area without a name
    areas = [u for u, (z, _) in board.areas.items() if z.get("name") in names]
    if any("name" not in z for z, _ in board.areas.values()):
        return "unresolved", "the geometry has no rule area names: dump it again", {}, [], None
    if name in board.bad_areas or "" in board.bad_areas:
        return "unresolved", "a rule area of that name has no supported geometry", {}, [], None
    if "component" in f:
        exact = [u for u in areas if set(f["keepout_layers"]) == set(board.areas[u][0]["layers"])]
        parts = board.refs.get(f["component"], [])
        cases = [((p, u), *board.part_in_area(p, u)) for p in parts for u in exact or areas]
        cases = cases if len(parts) == 1 else []
        return *_settle(cases), None
    vias = [v for v in board.g["vias"] if all(abs(a - b) <= 0.005 + 1e-6
                                              for a, b in zip(v["pos"], (f["via_x"], f["via_y"])))]
    label = _settle([((v["id"].lower(), u), *board.via_in_area(v, u)) for v in vias for u in areas])
    return *label, vias[0]["net"] if len(vias) == 1 else None


def _overlap(board: _Board, f: dict) -> tuple:
    a, b = (board.refs.get(f[k], []) for k in ("component_a", "component_b"))
    if len(a) != 1 or len(b) != 1 or a == b:
        return "unresolved", "a reference is missing or not unique", {}, [], None
    return *_settle([((a[0], b[0]), *board.yards_overlap(a[0], b[0]))]), None


def _unrouted(board: _Board, f: dict) -> tuple:
    net = f["net_name"]
    pads = board.pads.get(net, [])
    names = Counter(f"{board.footprints[p['footprint'].lower()]['ref']}.{p['number']}" for p in pads)
    if not pads or names != Counter(f["pads"]):
        return "unresolved", "the pads of the net differ from those the finding names", {}, [], None
    return *_settle([([p["id"].lower() for p in pads], *board.unrouted(net))]), net


_JOIN = {"KO-001": _keepout, "PM-001": _overlap, "RT-001": _unrouted}


def _in_drc(board: _Board, rule: str, objects, drc) -> bool:
    """Whether KiCad's strict DRC reports the rule's check on the finding's objects (a rule area is no offender)."""
    ids = set(objects) - set(board.areas)
    return any(type_ == CHECKED[rule] and (ids <= set(items) if rule == "PM-001" else ids & set(items))
               for type_, items in drc)


def _whole_board(board: _Board) -> dict:
    """{rule: [(objects, net, state, reason, witness)]} of every hit or near case on the board."""
    from shapely.strtree import STRtree
    out = {rule: [] for rule in CHECKED}
    for uid, (area, shape) in board.areas.items():
        for via in board.g["vias"] if area["rules"]["vias"] else ():
            state, reason, witness = board.via_in_area(via, uid)
            if state != "clear":
                out["KO-001"].append(((via["id"].lower(), uid), via["net"], state, reason, witness))
        for part in board.footprints if area["rules"]["footprints"] else ():
            state, reason, witness = board.part_in_area(part, uid)
            if state == "hit" or witness.get("touches"):
                out["KO-001"].append(((part, uid), None, state, reason, witness))
    pairs = set()
    for face in ("F", "B"):
        parts = [u for u, yards in board.yards.items() if face in yards]
        shapes = [board.yards[u][face] for u in parts]
        for i, j in zip(*STRtree(shapes).query(shapes, predicate="dwithin", distance=board.margin)) if parts else ():
            if i < j:
                pairs.add(tuple(sorted((parts[i], parts[j]))))
    for a, b in sorted(pairs):
        out["PM-001"].append(((a, b), None, *board.yards_overlap(a, b)))
    for net, pads in board.pads.items():
        if net and len(pads) > 1 and net not in board.routed:
            state, reason, witness = board.unrouted(net)
            if state != "clear":
                out["RT-001"].append((tuple(sorted(p["id"].lower() for p in pads)), net, state, reason, witness))
    return out


def judge(geometry: dict, findings: list, *, records: dict, known_analyzer: bool, drc: list | None = None) -> dict:
    """Label every (source, finding) and run the three rules over the whole board.

    records: dispositions.board_records items of the same board file; drc: [(check, item UUIDs)] of the current strict
    DRC, or None when there is none to compare with.
    """
    board, rows = _Board(geometry, records), []
    for source, f in findings:
        rule = f.get("rule_id") or "(no rule)"
        row = {"rule": rule, "source": source, "label": "open", "reason": "not judged by kai", "objects": [],
               "layer": f.get("layer"), "net": None, "witness": {}, "strict_drc": None, "finding": f}
        if rule in CHECKED and source == "pcb":
            if not known_analyzer:
                row.update(label="unresolved", reason="written by an analyzer version kai has not examined")
            elif missing := sorted(_REQUIRED[rule] & board.unsupported):
                row.update(label="unresolved", reason=f"unsupported geometry on the board: {', '.join(missing)}")
            else:
                try:
                    label, reason, witness, objects, net = _JOIN[rule](board, f)
                except (KeyError, TypeError) as exc:
                    label, reason, witness, objects, net = "unresolved", f"unexpected finding: {exc!r}", {}, [], None
                if objects and drc is not None:
                    row["strict_drc"] = "reported" if _in_drc(board, rule, objects, drc) else "not reported"
                    if label == "contradicted" and row["strict_drc"] == "reported":
                        label, reason = "unresolved", f"conflict: strict DRC reports {CHECKED[rule]} here ({reason})"
                row.update(label=label, reason=reason, witness=witness, objects=objects, net=net)
        rows.append(row)
    rules = defaultdict(Counter)
    for row in rows:
        rules[row["rule"]][row["label"]] += 1
    if sum(rules[rule][label] for rule in rules for label in LABELS) != len(findings):
        raise ContractError("/findings", "not every analyzer finding got exactly one label")
    confirmed = {(r["rule"], tuple(r["objects"])) for r in rows if r["label"] == "confirmed"}
    whole, kai_only = {}, []
    for rule, cases in _whole_board(board).items():
        bad = {"PM-001": board.bad_yards, "KO-001": board.bad_areas | board.bad_yards}.get(rule)
        whole[rule] = {"complete": not (_REQUIRED[rule] & board.unsupported or bad),
                       "confirmed": sum(c[2] == "hit" for c in cases),
                       "within_margin": sum(c[2] == "near" for c in cases)}
        if rule == "PM-001" and (bare := sorted(board.footprints[u]["ref"] for u, y in board.yards.items() if not y)):
            whole[rule]["without_courtyard"] = bare  # nothing to compare
        for objects, net, state, reason, witness in cases:
            objects = sorted(objects)
            if state == "hit" and (rule, tuple(objects)) not in confirmed:
                names = [board.footprints[u]["ref"] for u in objects if u in board.footprints]
                kai_only.append({"rule": rule, "objects": objects, "refs": names, "net": net, "reason": reason,
                                 "witness": witness,
                                 "strict_drc": None if drc is None else
                                 "reported" if _in_drc(board, rule, objects, drc) else "not reported"})
    emitted = Counter(r["rule"] for r in rows if r["source"] == "pcb")
    lists = {rule: {"emitted": emitted[rule], "cap": cap, "at_cap": emitted[rule] >= cap}
             for rule, cap in CAPS.items()} if known_analyzer else None
    return {"margin_mm": board.margin, "findings": rows, "kai_only": kai_only,
            "summary": {"findings": len(rows), "labels": dict(Counter(r["label"] for r in rows)),
                        "rules": {rule: dict(rules[rule]) for rule in sorted(rules)},
                        "open_by_severity": dict(Counter(str(r["finding"].get("severity")) for r in rows
                                                         if r["label"] != "contradicted")),
                        "whole_board": whole, "kai_only": len(kai_only),
                        "analyzer_lists": lists, "analyzer_known": known_analyzer,
                        "strict_drc_compared": drc is not None}}


def bound_inputs(run: Run, strict: dict | None) -> tuple[dict, dict]:
    """(everything a saved advisory rests on, {source: path of its analyzer file}); ValueError when the analyzer
    output is not of the current work files. strict: the current strict DRC result, or None."""
    from .export import _flat, work_files
    from .schematic import HAPPY_FILES, happy_current
    if not happy_current(run, pcb=True):
        raise ValueError("the analyzer output is missing, incomplete or not of the current work files: run kai happy")
    happy = core.read_json(run.reports / "happy-summary.json")
    if "sha256" not in happy["steps"].get("cross", {}):
        raise ValueError("cross_analysis.json is not bound to its inputs (an older kai happy): run kai happy again")
    paths = {s: run.path / "analysis" / happy["analysis_run"] / HAPPY_FILES[s] for s in SOURCES}
    comparable = strict is not None and not set(CHECKED.values()) & set(strict["not_raised"])
    drc = None if not comparable else sorted(
        [v["type"], sorted((i.get("uuid") or "").lower() for i in v["items"])]
        for key in ("violations", "unconnected", "excluded") for v in strict[key] if v["type"] in CHECKED.values())
    return {"work_files": _flat(work_files(run)), "analyzer_sha256": happy.get("analyzer_sha256"),
            "analysis": {s: happy["steps"][s]["sha256"] for s in SOURCES}, "strict_drc": drc,
            "engine_sha256": core.sha256_file(Path(__file__))}, paths


def cmd_advisory(a) -> int:
    from . import pcb_io, pcb_query
    from .acceptance import saved_strict
    from .check_inputs import run_manifest
    from .dispositions import board_records
    from .project import store
    run = Run.resolve(a.run)
    try:
        strict = saved_strict(run, run_manifest(run, "drc"))[1]
        inputs, paths = bound_inputs(run, strict)
    except ValueError as exc:
        core.print_json({"schema": SCHEMA, "state": "stale", "reason": str(exc)})
        return 1
    try:
        board = pcb_io.resolve_board(run, "work")
        hashes = pcb_io.input_hashes(run, board)
        if a.geometry:
            source = pcb_io.resolve_json_input(run, a.geometry, field="/geometry")
        else:
            from .pcb_snapshot import snapshot
            shot = snapshot(run, label="advisory")
            source = shot.geometry_path
            if source is None:
                core.die("advisory: " + "; ".join(e["reason"] for e in shot.result["errors"]), 1)
        geometry = pcb_query.load(source, "geometry", (), {}, pcb_query.Budgets())
        if geometry["provenance"]["input_hashes"] != hashes or geometry["provenance"]["simulated_removals"]:
            raise ContractError("/geometry", "not the current work board, project and rules")
        outputs = {s: core.read_json(path) for s, path in paths.items()}
        if bad := [paths[s].name for s, out in outputs.items() if not isinstance(out.get("findings"), list)]:
            raise ContractError("/analysis", f"no list of findings in {', '.join(bad)}")
        findings = [(s, f) for s, out in outputs.items() for f in out["findings"]]
        report = judge(geometry, findings, records=board_records(board.read_bytes())["items"], drc=inputs["strict_drc"],
                       known_analyzer=inputs["analyzer_sha256"] == ANALYZER_SHA256)
        if bound_inputs(run, strict)[0] != inputs or pcb_io.input_hashes(run, board) != hashes:
            raise ContractError("/work", "files changed while they were read")
    except (ContractError, ValueError) as exc:
        core.die(f"advisory refused: {exc}")
    report = {"schema": SCHEMA, "at": core.now(), "inputs": inputs, **report}
    store(run, "advisory", digest(inputs), report)
    core.print_json({"schema": SCHEMA, "state": "current", **report["summary"], "note": NOTE,
                     "report": str(run.reports / "advisory.json")})
    return 0


def saved(run: Run, strict: dict | None) -> tuple[str, dict | None, str, str]:
    """(state, report, reason, command that renews it) of the stored advisory for the current work files."""
    from .project import cached
    exists = (run.reports / "advisory.json").is_file()
    try:
        inputs = bound_inputs(run, strict)[0]
    except ValueError as exc:
        return ("stale" if exists else "not_run"), None, str(exc), "kai happy"
    hit = cached(run, "advisory", digest(inputs))
    if hit is None:
        why = "work, analyzer output or strict DRC changed since: run kai advisory" if exists else ""
        return ("stale" if exists else "not_run"), None, why, "kai advisory"
    return "current", hit, "", "kai advisory"
