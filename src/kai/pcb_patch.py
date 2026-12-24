"""Declarative kai.pcb-delta/2, compiled into the existing scratch builder.

The only mutation authority is two complete geometry snapshots. Keeping the
snapshots also keeps the dependency closure without another editable operation
list. Rebase examines changed UUIDs, their owners and placed-footprint children,
not unrelated objects. Compilation is transient; pcb_delta_ops remains the only
mutation engine.

export_delta(base, new, *, out_dir=None, budgets=None) and
rebase_delta(spec, onto, *, out_dir=None, budgets=None) return result envelopes.
Only delta.json is written; the caller publishes result.json. Geometry inputs are complete
snapshot envelopes, dump folders, or geometry.json accompanied by its matching
result.json. Raw geometry without extractor evidence is refused. Callers own
run locking, safe input resolution and a fresh scratch/pcb output directory.

Only the saved state is replayable (including the explicitly recorded saved
state of a 'both' dump). Refilled-only/counterfactual inputs, unrepresented
edits, metadata changes and grouped edits are refused. This is a geometry
contract, not an arbitrary KiCad serializer: group definitions and non-copper
artwork absent from geometry/1 cannot be transplanted.
"""
from __future__ import annotations

import copy
from contextlib import nullcontext
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
import time

from . import operation_context
from .pcb_contract import (PATCH_SCHEMA, GEOMETRY_SCHEMA, ContractError,
                           _object, _list, _provenance, _SHA, result_envelope,
                           validate_geometry, validate_hashes, validate_result)

KINDS = ("footprints", "pads", "tracks", "vias", "zones", "non_copper_pads", "copper_graphics")
CONTEXT = ("units", "frame", "layers", "outline")
MODEL = "kai.pcb-patch/1"


def _check(clock):
    if clock is not None:
        clock.check()


def _fail(path, reason):
    raise ContractError(path, reason)


def _canonical(value):
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _digest(value):
    return hashlib.sha256(json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _ring(points):
    points = [tuple(p) for p in points]
    if points[0] == points[-1]:
        points.pop()
    rotations = []
    for seq in (points, list(reversed(points))):
        smallest = min(seq)
        rotations.extend(tuple(seq[i:] + seq[:i]) for i, p in enumerate(seq) if p == smallest)
    return [list(p) for p in min(rotations)]


def _polys(polygons, clock=None):
    result = []
    for p in polygons:
        _check(clock)
        result.append({"outer": _ring(p["outer"]),
                       "holes": sorted((_ring(h) for h in p["holes"]), key=repr)})
    return sorted(result, key=repr)


def normalize(geometry, *, clock=None):
    """Schema equivalences only: no coordinate rounding, tolerance or identity matching."""
    _check(clock)
    validate_geometry(geometry)
    g = copy.deepcopy(geometry)
    p = g["provenance"]
    if p["simulated_removals"] or p["fill_mode"] == "refill":
        _fail("/provenance", "replay requires non-counterfactual saved fill evidence")
    if p["tolerance"] != 0.005:
        _fail("/provenance/tolerance", "the existing builder extracts at 0.005 mm")
    for key, value in p["input_hashes"].items():
        p["input_hashes"][key] = value.lower() if value else None
    g["outline"] = _polys(g["outline"], clock)
    g["nets"].sort()
    for kind in KINDS:
        g.setdefault(kind, [])
        for item in g[kind]:
            _check(clock)
            for key in ("id", "footprint", "group"):
                if item.get(key) is not None:
                    item[key] = item[key].lower()
            maps = []
            if kind == "footprints":
                maps.append(item["courtyards"])
                for layer in ("F.CrtYd", "B.CrtYd"):
                    item["courtyards"].setdefault(layer, [])
            elif kind in ("pads", "vias"):
                states = item.get("copper_by_fill")
                if p["fill_mode"] == "both" and states is None:
                    _fail(f"/{kind}/{item['id']}/copper_by_fill", "saved copper evidence missing")
                saved = states["saved"] if states is not None else item["copper"]
                item["copper"] = copy.deepcopy(saved)
                item["copper_by_fill"] = {"saved": item["copper"], "refilled": None}
                maps.append(item["copper"])
            elif kind == "zones":
                item["outline"] = _polys(item["outline"], clock)
                item["fills"]["refilled"] = None
                maps.append(item["fills"]["saved"])
            elif kind == "copper_graphics":
                item["polygons"] = _polys(item["polygons"], clock)
            for mapping in maps:
                for layer in mapping:
                    mapping[layer] = _polys(mapping[layer], clock)
        g[kind].sort(key=lambda i: i["id"])
    p["fill_mode"] = "saved"
    return _canonical(g)


def _items(g):
    return {item["id"]: (kind, item) for kind in KINDS for item in g[kind]}


def _extractors(tool):
    found = {}
    for name, label in (("kicad_ops.py", "kicad_ops"), ("pcb_geometry_ops.py", "pcb_geometry_ops")):
        match = re.search(re.escape(label) + r" sha256=([0-9a-fA-F]{64})(?:;|$)", tool)
        if match is None:
            _fail("/evidence/tool_version", f"snapshot lacks {name} extraction evidence")
        found[name] = match[1].lower()
    backend_match = re.search(r"kicad_backend=([^;]+)(?:;|$)", tool)
    if backend_match is not None:
        found["kicad_backend"] = backend_match[1].strip()
    runtime_match = re.search(r"swig_runtime sha256=([0-9a-fA-F]{64})(?:;|$)", tool)
    if runtime_match is not None:
        found["swig_runtime.py"] = runtime_match[1].lower()
    return found


def _load_snapshot(value, budgets, clock):
    from .pcb_build import load_delta
    from .pcb_query import check_input_size
    from .pcb_snapshot import Snapshot
    _check(clock)
    if isinstance(value, Snapshot):
        check_input_size(value, "snapshot", budgets)
        value = value.result
    if not isinstance(value, dict):
        path = Path(value)
        if path.is_dir():
            path = path / "result.json"
        check_input_size(path, "snapshot", budgets)
        value = load_delta(path)
        if value.get("schema") == GEOMETRY_SCHEMA:
            raw = value
            companion = path.with_name("result.json")
            check_input_size(companion, "snapshot evidence", budgets)
            value = load_delta(companion)
            if value.get("data") != raw:
                _fail("/evidence", "geometry does not match its snapshot result")
    validate_result(value)
    if value["schema_version"] != GEOMETRY_SCHEMA or not value["ok"]:
        _fail("/evidence", "complete geometry snapshot evidence required")
    g = normalize(value["data"], clock=clock)
    evidence = {"geometry_sha256": _digest(g),
                "provenance": copy.deepcopy(value["data"]["provenance"]),
                "extractor_hashes": _extractors(value["tool_version"])}
    return g, evidence


def _compatible(a, b):
    for key in ("kicad_version", "tolerance"):
        if a["provenance"][key] != b["provenance"][key]:
            _fail("/evidence/" + key, "incomparable geometry extractions")
    if a["extractor_hashes"] != b["extractor_hashes"]:
        _fail("/evidence/extractor_hashes", "incomparable extractor evidence")


def _evidence(value):
    _object(value, "/evidence", ("sources", "binding", "postimage_sha256",
                                "validator_sha256", "normalizer_sha256"))
    for key in ("postimage_sha256", "validator_sha256", "normalizer_sha256"):
        if not isinstance(value[key], str) or not _SHA.fullmatch(value[key]):
            _fail("/evidence/" + key, "expected SHA256")
    sources = _list(value["sources"], "/evidence/sources")
    if len(sources) < 2:
        _fail("/evidence/sources", "base and new snapshot evidence required")
    for i, source in enumerate(sources):
        p = f"/evidence/sources/{i}"
        _object(source, p, ("geometry_sha256", "provenance", "extractor_hashes"))
        if not isinstance(source["geometry_sha256"], str) or not _SHA.fullmatch(source["geometry_sha256"]):
            _fail(p + "/geometry_sha256", "expected SHA256")
        prov = _provenance(source["provenance"], p + "/provenance")
        if prov["simulated_removals"] or prov["fill_mode"] == "refill" or prov["tolerance"] != 0.005:
            _fail(p + "/provenance", "saved-state builder-compatible evidence required")
        _object(source["extractor_hashes"], p + "/extractor_hashes", ("kicad_ops.py", "pcb_geometry_ops.py"),
                ("kicad_backend", "swig_runtime.py"))
        for key, digest in source["extractor_hashes"].items():
            if key == "kicad_backend":
                if not isinstance(digest, str) or not digest.strip():
                    _fail(p + "/extractor_hashes", "expected non-empty kicad_backend name")
            elif not isinstance(digest, str) or not _SHA.fullmatch(digest):
                _fail(p + "/extractor_hashes", "expected extractor SHA256")
        _compatible(sources[0], source)
    binding = value["binding"]
    if type(binding) is not int or not 0 <= binding < len(sources):
        _fail("/evidence/binding", "expected source evidence index")
    return sources[binding]


def _bound_snapshot(geometry, evidence, path):
    if _digest(geometry) != evidence["geometry_sha256"].lower():
        _fail(path, "snapshot differs from recorded extraction evidence")
    provenance = copy.deepcopy(evidence["provenance"])
    provenance["fill_mode"] = "saved"
    provenance["input_hashes"] = {
        key: value.lower() if value else None
        for key, value in provenance["input_hashes"].items()}
    if provenance != geometry["provenance"]:
        _fail(path + "/provenance", "snapshot contradicts recorded extraction evidence")


def validate_patch(spec, current=None, *, input_hashes=None, clock=None):
    """Strict /2 structure, complete snapshots, evidence and full bound preimage."""
    _object(spec, "", ("schema", "input_hashes", "before", "after", "evidence"))
    if spec["schema"] != PATCH_SCHEMA:
        _fail("/schema", "expected kai.pcb-delta/2")
    validate_hashes(spec["input_hashes"])
    before, after = normalize(spec["before"], clock=clock), normalize(spec["after"], clock=clock)
    binding = _evidence(spec["evidence"])
    _bound_snapshot(before, binding, "/before")
    if _digest(after) != spec["evidence"]["postimage_sha256"].lower():
        _fail("/after", "postimage differs from recorded derivation evidence")
    if spec["evidence"]["binding"] == 0:
        _bound_snapshot(after, spec["evidence"]["sources"][1], "/after")
    elif after["provenance"] != before["provenance"]:
        _fail("/after/provenance", "rebased postimage must retain target extraction provenance")
    for hashes in (before["provenance"]["input_hashes"], binding["provenance"]["input_hashes"],
                   input_hashes if input_hashes is not None else spec["input_hashes"]):
        validate_hashes(dict(hashes))
        if {k: v.lower() if v else None for k, v in hashes.items()} != {
                k: v.lower() if v else None for k, v in spec["input_hashes"].items()}:
            _fail("/input_hashes", "stale input hash")
    for key in ("kicad_version", "tolerance", "fill_mode", "simulated_removals"):
        if before["provenance"][key] != after["provenance"][key]:
            _fail("/after/provenance/" + key, "incomparable geometry extractions")
    for key in ("project", "rules"):
        if before["provenance"]["input_hashes"][key] != after["provenance"]["input_hashes"][key]:
            _fail("/after/provenance/input_hashes/" + key, "sidecar changes are unsupported")
    for key in CONTEXT:
        if before[key] != after[key]:
            _fail("/" + key, "board context changes are unsupported")
    if set(before["nets"]) - set(after["nets"]):
        _fail("/nets", "net deletion is unsupported")
    if current is not None and normalize(current, clock=clock) != before:
        _fail("/before", "current geometry differs from the full bound preimage")
    return spec


@dataclass(frozen=True)
class CompiledDelta:
    delta: dict
    order: list
    addition_ids: list


def compile_delta(spec, current, *, clock=None):
    """Compile declarative snapshots; prove complete accounting with the shared verifier."""
    from . import pcb_build
    validate_patch(spec, current, clock=clock)
    before, after = normalize(spec["before"], clock=clock), normalize(spec["after"], clock=clock)
    old, new = _items(before), _items(after)
    operations, generated = [], []

    def add(op, identity=None):
        operations.append(op)
        generated.append(identity)

    for uid in sorted(old.keys() | new.keys()):
        _check(clock)
        kind, x = old.get(uid, (None, None))
        other_kind, y = new.get(uid, (None, None))
        kind = kind or other_kind
        if x == y:
            continue
        if x is not None and y is not None and kind != other_kind:
            _fail("/changes/" + uid, "object kind replacement is unsupported")
        if any(s is not None and s["group"] is not None for s in (x, y)):
            _fail("/changes/" + uid, "grouped edits require unavailable group-definition evidence")
        if x is not None and y is not None and x["locked"] != y["locked"]:
            _fail("/changes/" + uid, "lock metadata changes are unsupported")
        if y is None:
            if kind not in ("tracks", "vias", "zones"):
                _fail("/changes/" + uid, "unsupported removal kind")
            add({"op": "remove", "id": uid})
        elif x is None:
            if y["locked"]:
                _fail("/changes/" + uid, "locked additions are unsupported")
            if kind == "tracks":
                keys = ("net", "layer", "kind", "start", "end", "width") + (("mid",) if y["kind"] == "arc" else ())
                add({"op": "add_segment", "item": {k: y[k] for k in keys}}, uid)
            elif kind == "vias":
                keys = ("net", "pos", "kind", "layers", "diameter", "drill", "copper")
                add({"op": "add_via", "item": {k: y[k] for k in keys}}, uid)
            else:
                _fail("/changes/" + uid, "unsupported addition kind")
        elif kind == "footprints":
            if any(x[k] != y[k] for k in ("pos", "rotation", "side")):
                add({"op": "placement", "id": uid, "value": [*y["pos"], y["rotation"], y["side"]]})
            if x["reference_text"] != y["reference_text"]:
                add({"op": "reference_text", "id": uid, "pos": y["reference_text"]["pos"],
                     "rotation": y["reference_text"]["rotation"]})
        elif kind in ("pads", "tracks") and x["net"] != y["net"]:
            add({"op": "pad_net" if kind == "pads" else "track_net", "id": uid, "net": y["net"]})
        elif kind == "zones" and x["rule_area"] and x["outline"] != y["outline"] and x["footprint"] is None:
            add({"op": "rule_area_replace", "id": uid, "outline": y["outline"]})
    legacy = {"schema": "kai.pcb-delta/1", "input_hashes": before["provenance"]["input_hashes"],
              "new_nets": sorted(set(after["nets"]) - set(before["nets"])), "operations": operations}
    order = pcb_build.check_delta(legacy, before)
    changes = pcb_build.verify_changes(before, after, legacy, generated)
    _check(clock)
    if changes and not operations:
        _fail("/changes", "derived geometry changes require an explicit supported operation")
    return CompiledDelta(legacy, order, generated)


def verify_replay(spec, before, after):
    """Do not inherit the procedural verifier's allowances as /2 postconditions."""
    validate_patch(spec, before)
    actual, expected = normalize(after), normalize(spec["after"])
    actual["provenance"]["input_hashes"]["board"] = expected["provenance"]["input_hashes"]["board"]
    if actual != expected:
        _fail("/after", "saved board differs from the complete declared postimage")


def _closure(before, after):
    old, new = _items(before), _items(after)
    touched = {u for u in old.keys() | new.keys() if old.get(u) != new.get(u)}
    owners = set()
    for uid in touched:
        for kind, item in (old.get(uid, (None, {})), new.get(uid, (None, {}))):
            if kind == "footprints":
                owners.add(uid)
            elif item.get("footprint"):
                owners.add(item["footprint"])
    dependencies = touched | owners
    for inventory in (old, new):
        dependencies.update(u for u, (_, item) in inventory.items() if item.get("footprint") in owners)
    return dependencies, owners


def _conflict(uid, before, after, current, reason):
    def record(value):
        return {"kind": value[0], "item": value[1]} if isinstance(value, tuple) else value
    return {"path": "/objects/" + uid, "id": uid, "reason": reason,
            "before": record(before), "after": record(after), "current": record(current)}


def _compose(spec, onto, clock):
    before, after = normalize(spec["before"], clock=clock), normalize(spec["after"], clock=clock)
    old, new, target = _items(before), _items(after), _items(onto)
    dependencies, owners = _closure(before, after)
    conflicts, selected = [], dict(target)
    for key in CONTEXT:
        if onto[key] != before[key]:
            conflicts.append({"path": "/" + key, "reason": "target board context differs"})
    for owner in sorted(owners):
        def children(inventory):
            return {u for u, (_, item) in inventory.items() if item.get("footprint") == owner}
        current_children = children(target)
        if current_children not in (children(old), children(new)):
            conflicts.append(_conflict(owner, sorted(children(old)), sorted(children(new)),
                                       sorted(current_children), "footprint child inventory differs"))
    for uid in sorted(dependencies):
        _check(clock)
        x, y, current = old.get(uid), new.get(uid), target.get(uid)
        if current == y:
            continue
        if current != x:
            conflicts.append(_conflict(uid, x, y, current, "full preimage/postimage mismatch"))
        elif y is None:
            selected.pop(uid, None)
        else:
            selected[uid] = y
    required_nets = {item["net"] for u in dependencies for _, item in [old.get(u, (None, {}))]
                     if "net" in item}
    if missing := required_nets - set(onto["nets"]):
        conflicts.append({"path": "/nets", "reason": "missing dependency nets: " + repr(sorted(missing))})
    if conflicts:
        return None, conflicts
    result = copy.deepcopy(onto)
    for kind in KINDS:
        result[kind] = [copy.deepcopy(item) for k, item in selected.values() if k == kind]
    result["nets"] = sorted(set(onto["nets"]) | (set(after["nets"]) - set(before["nets"])))
    return normalize(result, clock=clock), []


def _accounting(spec):
    old, new = _items(spec["before"]), _items(spec["after"])
    return {"added": sorted(new.keys() - old.keys()), "removed": sorted(old.keys() - new.keys()),
            "changed": sorted(u for u in old.keys() & new.keys() if old[u] != new[u])}


def _run(operation, compute, out_dir, budgets):
    active = operation_context.current()
    scope = nullcontext((None, False)) if out_dir is None and active is None else (
        operation_context.operation_scope(
            active.root if out_dir is None else Path(out_dir), "pcb." + operation,
            storage=None if out_dir is None else Path(out_dir) / "operations"))
    with scope as (context, owner):
        result = _compute(operation, compute, out_dir, budgets, context)
        if owner:
            context.finish(result=result)
        return result


def _compute(operation, compute, out_dir, budgets, context):
    from .pcb_query import Budgets, BudgetExceeded, Clock, check_budgets
    budgets = Budgets() if budgets is None else budgets
    if context is not None:
        budgets = replace(budgets, timeout_s=context.allowance(budgets.timeout_s))
    parameters = {"operation": operation, "budgets": check_budgets(budgets)}
    if context is not None:
        parameters["stage_receipt"] = context.reference()
    started = time.monotonic()
    clock = Clock(time.perf_counter(), budgets)
    try:
        if context is not None:
            context.begin("verification", per_stage_timeout_s=budgets.timeout_s)
        spec, conflicts = compute(budgets, clock)
        clock.check()
        data = {"conflicts": conflicts} if conflicts else {"delta": spec, "accounting": _accounting(spec)}
        errors = [{"path": c["path"], "reason": c["reason"]} for c in conflicts]
        complete = "incomplete" if conflicts else "complete"
        if context is not None:
            context.end("completed" if not conflicts else "incomplete", conflicts=conflicts)
        if complete == "complete":
            content = (json.dumps(spec, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
            clock.check()
            data["files"] = []
            if out_dir is not None:
                context.begin("publication")
                artifact = context.publish_artifact(Path(out_dir) / "delta.json", content)
                data["files"].append({"name": "delta.json", "format": "json", "bytes": len(content),
                                      "sha256": hashlib.sha256(content).hexdigest()})
                context.end(artifacts=[artifact])
    except BudgetExceeded as exc:
        data, complete = None, "timed_out" if exc.timed_out else "incomplete"
        errors = [{"path": "/budgets", "reason": str(exc)}]
    except (ContractError, OSError, ValueError, TypeError, KeyError) as exc:
        data, complete = None, "incomplete"
        errors = [{"path": getattr(exc, "path", "/input"), "reason": str(exc)}]
    if context is not None:
        if context.active is not None:
            context.end(complete, errors=errors)
        context.outcomes = {"execution": "completed", "checks": {"completed": complete == "complete",
                                                               "completeness": complete, "errors": errors},
                            "adoption": {"status": "not_applicable", "eligible_without_approval": False}}
    result = result_envelope(
        schema_version=MODEL, model_version=MODEL, tool_version=MODEL,
        input_hashes={"spec": _digest(spec)} if complete == "complete" else {"spec": None},
        parameters=parameters, elapsed_s=time.monotonic() - started,
        data=data, completeness=complete, errors=errors)
    return result


def export_delta(base, new, *, out_dir=None, budgets=None):
    """Export complete snapshot evidence; additions retain new's UUIDs once and forever."""
    def compute(budgets, clock):
        before, a = _load_snapshot(base, budgets, clock)
        after, b = _load_snapshot(new, budgets, clock)
        _compatible(a, b)
        spec = {"schema": PATCH_SCHEMA, "input_hashes": before["provenance"]["input_hashes"],
                "before": before, "after": after,
                "evidence": {"sources": [a, b], "binding": 0,
                             "postimage_sha256": _digest(after),
                             "validator_sha256": hashlib.sha256(
                                 Path(__file__).with_name("pcb_contract.py").read_bytes()).hexdigest(),
                             "normalizer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}}
        compile_delta(spec, before, clock=clock)
        return spec, []
    return _run("export", compute, out_dir, budgets)


def rebase_delta(spec, onto, *, out_dir=None, budgets=None):
    """All-or-nothing three-way replay; unrelated target state remains byte-for-byte in snapshots."""
    def compute(budgets, clock):
        from .pcb_build import load_delta
        from .pcb_query import check_input_size
        check_input_size(spec, "spec", budgets)
        source = spec if isinstance(spec, dict) else load_delta(spec)
        validate_patch(source, clock=clock)
        compile_delta(source, source["before"], clock=clock)
        target, evidence = _load_snapshot(onto, budgets, clock)
        _compatible(source["evidence"]["sources"][0], evidence)
        after, conflicts = _compose(source, target, clock)
        if conflicts:
            return None, conflicts
        rebased = copy.deepcopy(source)
        rebased.update(before=target, after=after, input_hashes=target["provenance"]["input_hashes"])
        rebased["evidence"]["sources"].append(evidence)
        rebased["evidence"]["binding"] = len(rebased["evidence"]["sources"]) - 1
        rebased["evidence"]["postimage_sha256"] = _digest(after)
        try:
            compile_delta(rebased, target, clock=clock)
        except ContractError as exc:
            return None, [{"path": exc.path, "reason": exc.reason}]
        return rebased, []
    return _run("rebase", compute, out_dir, budgets)
