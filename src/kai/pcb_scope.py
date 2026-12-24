"""Engine-independent exact endpoint scope diagnostics; never acceptance or electrical qualification."""
from __future__ import annotations

from collections import defaultdict
import math

from . import core
from .pcb_build import resolve_id
from .pcb_connectivity import connectivity
from .pcb_contract import ContractError, _object, _text, _uuid, validate_hashes
from .pcb_diff import _Compare, FILL_ASPECTS
from .pcb_query import (Budgets, KINDS, check_budgets, content_hash, execute, load,
                        resolve)

SCHEMA = "kai.pcb-scope/1"
VERSION = "kai.pcb-scope-result/1"


def _ids(value, path):
    if not isinstance(value, list):
        raise ContractError(path, "expected UUID list")
    for i, entry in enumerate(value):
        _uuid(entry, f"{path}/{i}")
    if len({v.lower() for v in value}) != len(value):
        raise ContractError(path, "duplicate UUID")


def validate_spec(spec):
    _object(spec, "/spec", ("schema", "input_hashes", "connections", "immutable", "exclusions"),
            ("critical_copper",))
    if spec["schema"] != SCHEMA:
        raise ContractError("/spec/schema", f"expected {SCHEMA}")
    validate_hashes(spec["input_hashes"])
    goals = spec["connections"]
    if not isinstance(goals, list) or not goals:
        raise ContractError("/spec/connections", "expected non-empty list")
    ids = set()
    for i, goal in enumerate(goals):
        path = f"/spec/connections/{i}"
        _object(goal, path, ("id", "net", "pads"))
        _text(goal["id"], path + "/id")
        _text(goal["net"], path + "/net")
        if goal["id"] in ids:
            raise ContractError(path + "/id", "duplicate goal id")
        ids.add(goal["id"])
        if not isinstance(goal["pads"], list) or len(goal["pads"]) < 2:
            raise ContractError(path + "/pads", "expected at least two exact pads")
        selectors = set()
        for pad in goal["pads"]:
            if isinstance(pad, dict) and "uuid" in pad:
                _object(pad, path + "/pads", ("uuid",))
                _uuid(pad["uuid"], path + "/pads/uuid")
                selector = ("uuid", pad["uuid"].lower())
            else:
                _object(pad, path + "/pads", ("ref", "number"))
                for key in ("ref", "number"):
                    _text(pad[key], path + "/pads/" + key)
                selector = ("ref", pad["ref"], pad["number"])
            if selector in selectors:
                raise ContractError(path + "/pads", "duplicate endpoint")
            selectors.add(selector)
    _ids(spec["immutable"], "/spec/immutable")
    if "critical_copper" in spec:
        _ids(spec["critical_copper"], "/spec/critical_copper")
    if not isinstance(spec["exclusions"], list):
        raise ContractError("/spec/exclusions", "expected descriptive list")
    for exclusion in spec["exclusions"]:
        _text(exclusion, "/spec/exclusions")
    return spec


def _resolve_pad(geometry, pads, selector):
    uuid = (selector["uuid"] if "uuid" in selector
            else resolve_id(geometry, selector["ref"], selector["number"]))
    record = pads.get(uuid.lower())
    if record is None:
        raise ContractError("/endpoint", "UUID does not identify an extracted copper pad")
    return record[0]


def applied_moves(run):
    """({"label", "at", "reason", "moved"} of every applied edit that no rollback reverted, newest first; problems)."""
    reverted = {i for rb in run.meta.get("rollbacks", []) for i in (  # `--to original` undoes all without listing them
        range(rb["accepted_count"]) if rb.get("original") else rb.get("reverted", []))}
    out, problems = [], []
    for i, entry in enumerate(run.meta["accepted"]):
        kind, _, label = entry["candidate"].partition(":")
        if kind != "manual" or i in reverted:
            continue
        try:
            report = core.read_json(run.reports / f"edit-{label}.json") or {}
            if report["applied"]["at"] != entry["at"]:
                raise ValueError("another application")
            moved = [{"ref": m["ref"], "flipped": m["flipped"],
                      **{side: {k: m[side][k] for k in ("pos", "rot")} for side in ("before", "after")}}
                     for m in report.get("pcb", {}).get("footprints", {}).get("moved", [])]
            out.append({**{k: entry[k] for k in ("at", "reason")}, "label": label, "moved": moved})
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            problems.append(f"applied edit {label}: no usable report ({type(exc).__name__}), its moves are not linked")
    return out[::-1], problems


def _applied_edit(edits, ref, before, after):
    """The newest applied edit that made exactly this move, None when there is none."""
    def same(pose, reported):
        turn = (pose["rotation"] - reported["rot"] + 180) % 360 - 180
        return math.dist(pose["pos"], reported["pos"]) <= 1e-4 and abs(turn) <= 1e-3
    return next(({k: edit[k] for k in ("label", "at", "reason")} for edit in edits for m in edit["moved"]
                 if m["ref"] == ref and m["flipped"] == (before["side"] != after["side"])
                 and same(before, m["before"]) and same(after, m["after"])), None)


def scope(base, new, spec, *, edits=(), budgets=Budgets()):
    """Evaluate refilled physical membership and immutable facts, independent of the producing engine.

    Unknown evidence is a non-ok envelope with partial findings. Disconnected goals or changed
    immutable objects are a complete diagnostic of an incomplete scope, not a failed computation.
    critical_copper is optional, exact, and reported separately; absent never selects global nets.
    edits (applied_moves) only name the applied edit behind a moved footprint; they never change a state.
    """
    validate_spec(spec)
    parameters = {"spec": spec, "fills": "refilled", "budgets": check_budgets(budgets)}
    state = {"summary": {"overall": "unknown"}, "connections": [
        {**g, "status": "unknown", "endpoints": [], "components": [], "reasons": []}
        for g in spec["connections"]], "immutable": {"state": "unknown", "findings": [], "moved_footprints": []},
        "critical_lock": {"state": "unknown" if "critical_copper" in spec else "not_evaluated", "items": []},
        "exclusions": spec["exclusions"], "diagnostic_only": True,
        "limitations": ["Not electrical qualification or acceptance/final.",
                        "Only canonical extracted properties are compared; unextracted properties are not certified.",
                        "immutable findings[].local separates a move from a local change; it never accepts either.",
                        "moved_footprints[].applied_edit names a matching applied edit; it approves nothing here."]}

    def compute(clock, hashes, warnings):
        hashes["spec"] = content_hash(spec)
        b = load(base, "base", (*KINDS, "outline"), hashes, budgets)
        bound = {k: v.lower() if v else None for k, v in spec["input_hashes"].items()}
        actual = {k: v.lower() if v else None for k, v in b["provenance"]["input_hashes"].items()}
        if bound != actual:
            raise ContractError("/spec/input_hashes", "scope does not bind baseline input hashes")
        n = load(new, "new", (*KINDS, "outline"), hashes, budgets)
        for key in ("tolerance", "kicad_version"):
            if b["provenance"][key] != n["provenance"][key]:
                raise ContractError("/new/provenance/" + key, "incomparable extraction")
        if b["frame"] != n["frame"]:
            raise ContractError("/new/frame", "incomparable board frames")
        for role, g in (("base", b), ("new", n)):
            if g["provenance"]["simulated_removals"]:
                raise ContractError("/" + role, "counterfactual geometry cannot establish completion")
            if g["provenance"]["fill_mode"] not in ("refill", "both"):
                raise ContractError("/" + role, "refilled extraction required")
        left, right = resolve(b, "refilled", "base"), resolve(n, "refilled", "new")
        before = {u: (k, r) for k, records in left.items() for u, r in records.items()}
        after = {u: (k, r) for k, records in right.items() for u, r in records.items()}
        compare = _Compare(b["provenance"]["tolerance"], clock)
        owners = left["footprints"], right["footprints"]
        findings = state["immutable"]["findings"]
        carried = defaultdict(list)  # footprint UUID -> its changed immutable items
        for uuid in spec["immutable"]:
            a, z = before.get(uuid.lower()), after.get(uuid.lower())
            entry = {"id": uuid, "status": "unknown", "aspects": []}
            if a is not None:
                entry["before"] = a[1][0]
                if z is None or z[0] != a[0]:
                    entry["status"] = "missing"
                else:
                    aspects, notes, _ = compare.aspects(a[0], a[1][0], z[1][0], a[1][1], z[1][1])
                    entry.update(after=z[1][0], aspects=sorted(aspects - FILL_ASPECTS),
                                 equivalences=sorted(notes), fill_changes=sorted(aspects & FILL_ASPECTS))
                    entry["status"] = "changed" if aspects - FILL_ASPECTS else "unchanged"
                    if entry["status"] == "changed":
                        clock.check()
                        local = entry["local"] = compare.local(a[0], a[1], z[1], owners, b["layers"])
                        if local["motion"] and local["motion"]["flipped"]:  # no common layer: aspects saw no shape
                            entry["aspects"] = sorted({*entry["aspects"], *local["aspects"]})
                        if local["frame"] == "footprint":
                            uid = (a[1][0]["id"] if a[0] == "footprints" else a[1][0]["footprint"]).lower()
                            carried[uid].append(uuid)
            findings.append(entry)
        placements = [[{k: side[uid][0][k] for k in ("pos", "rotation", "side")} for side in owners] for uid in carried]
        state["immutable"]["moved_footprints"] = [
            {"id": owners[0][uid][0]["id"], "ref": owners[0][uid][0]["ref"], "before": old, "after": now,
             "items": carried[uid], "applied_edit": _applied_edit(edits, owners[0][uid][0]["ref"], old, now)}
            for uid, (old, now) in zip(carried, placements) if old != now]
        state["immutable"]["state"] = ("unknown" if any(f["status"] == "unknown" for f in findings)
                                        else "changed" if any(f["status"] != "unchanged" for f in findings)
                                        else "unchanged")
        if "critical_copper" in spec:
            items = state["critical_lock"]["items"]
            for uuid in spec["critical_copper"]:
                z = after.get(uuid.lower())
                valid = z and z[0] in ("tracks", "vias", "zones", "pads", "copper_graphics")
                items.append({"id": uuid, "state": ("locked" if z[1][0]["locked"] else "unlocked")
                              if valid else "unknown"})
            state["critical_lock"]["state"] = ("unknown" if any(i["state"] == "unknown" for i in items)
                else "unlocked" if any(i["state"] == "unlocked" for i in items) else "locked")
        nets = sorted({g["net"] for g in spec["connections"]} & set(n["nets"]))
        connected = connectivity(n, fills="refilled", zone_fills=True, nets=nets, budgets=budgets)
        if not connected["ok"]:
            from .pcb_query import refuse_like
            refuse_like(connected)
        for goal in state["connections"]:
            clock.check()
            endpoint_ids = set()
            for selector in goal["pads"]:
                try:
                    old_pad = _resolve_pad(b, left["pads"], selector)
                    new_pad = _resolve_pad(n, right["pads"], selector)
                    uuid = old_pad["id"]
                    if (new_pad["id"].lower() != uuid.lower()
                            or old_pad["net"] != goal["net"] or new_pad["net"] != goal["net"]
                            or old_pad["number"] != new_pad["number"]
                            or old_pad["footprint"].lower() != new_pad["footprint"].lower()):
                        raise ContractError("/endpoint", "endpoint identity or net changed")
                    if uuid.lower() in endpoint_ids:
                        raise ContractError("/endpoint", "selectors identify the same physical pad")
                    endpoint_ids.add(uuid.lower())
                    goal["endpoints"].append({"selector": selector, "id": uuid})
                except ContractError as exc:
                    goal["reasons"].append(str(exc))
            components = connected["data"]["nets"].get(goal["net"], {}).get("components", [])
            memberships = []
            for endpoint in goal["endpoints"]:
                members = [c["index"] for c in components
                           if any(p["id"].lower() == endpoint["id"].lower() for p in c["pads"])]
                endpoint["components"] = members
                memberships.append(set(members))
                if not members:
                    goal["reasons"].append("endpoint has no extracted physical component")
            used = set().union(*memberships)
            goal["components"] = [c for c in components if c["index"] in used]
            if not goal["reasons"]:
                goal["status"] = "connected" if set.intersection(*memberships) else "disconnected"
        counts = {status: sum(g["status"] == status for g in state["connections"])
                  for status in ("connected", "disconnected", "unknown")}
        state["counts"] = counts
        state["summary"]["overall"] = ("unknown" if counts["unknown"] or state["immutable"]["state"] == "unknown"
            else "incomplete" if counts["disconnected"] or state["immutable"]["state"] == "changed" else "complete")
        return state

    result = execute(VERSION, __file__, parameters, budgets, compute)
    # Baseline binding is a caller refusal, before a diagnostic can be trusted.
    if result["errors"] and result["errors"][0]["path"] == "/spec/input_hashes":
        raise ContractError("/spec/input_hashes", result["errors"][0]["reason"])
    if not result["ok"] or state["summary"]["overall"] == "unknown":
        if not result["ok"]:
            state["summary"]["overall"] = "unknown"
        result.update(ok=False, data=None, partial=state)
        if result["completeness"] == "complete":
            result["completeness"] = "incomplete"
            result["errors"].append({"path": "/scope", "reason": "scope evidence is unknown"})
    return result
