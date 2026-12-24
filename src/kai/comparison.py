"""Explain fresh board measurements without applying edits, refreshing candidates, or granting approval."""
from __future__ import annotations

import json
import math
import secrets
from xml.etree.ElementTree import ParseError

from . import check_inputs, core, edit, export, route_source, routing
from .acceptance import acceptance_gate, strict_drc, strict_raise
from .board import board_facts, compute_metrics, critical_set, integrity, run_drc
from .pcb_drc_diff import drc_diff
from .pcb_route_spec import policy_sha256
from .rules import _load_pro, rule_relaxations
from .schematic import diff_netlists, parse_netlist


def _pad(facts, ref):
    matches = [pad for fp in facts["footprints"] for pad in fp["pads"]
               if f"{fp['ref']}.{pad['number']}" == ref]
    return matches[0] if len(matches) == 1 else None


def pad_distance(facts, pair):
    if not pair:
        return None
    a, b = (_pad(facts, ref) for ref in pair)
    if not a or not b or a is b:
        return None
    # KiCad facts contain transformed absolute pad centers, including flipped footprints.
    return round(math.dist(a["pos"], b["pos"]), 6)


def _artifact(run, path):
    return {"path": path.relative_to(run.path).as_posix(), "sha256": core.sha256_file(path)}


def _choices(run, ids, labels):
    folder = run.path / "candidates"
    names = sorted(p.name for p in folder.glob("*") if p.is_dir())
    chosen = []
    for cid in ids or ([] if labels else names):
        matches = [cid] if cid in names else [n for n in names if n.startswith(cid)]
        if len(matches) != 1:
            core.die(f"expected one candidate matching {cid!r}, got {len(matches)}")
        chosen.append(("candidate", matches[0]))
    chosen.extend(("edit", label) for label in labels)
    if not chosen or len({(kind, name.casefold()) for kind, name in chosen}) != len(chosen):
        core.die("specify distinct routing candidates or --edit LABEL copies to compare")
    return chosen


def _source(run, kind, name):
    if kind == "edit":
        root, pcb, revision = route_source.select(run, "edit:" + name)
        return root, pcb, revision, None
    path = run.path / "candidates" / name
    record = core.read_json(path / "candidate.json", {})
    if record.get("id") != name or not (record.get("route") or {}).get("ok"):
        raise ValueError("candidate missing or routing failed")
    if record.get("source_revision") or record.get("derived_edit"):
        raise ValueError(f"edit-derived candidate: compare the derived --edit {record.get('derived_edit')!r}")
    _, pcb = routing.candidate_paths(run, record)
    return path / "project", pcb, None, record


def _project_hashes(run, root):
    return edit.tree_hashes(edit.tree_files(root, run.meta["copied_dirs"]))


def affected_objects(base, new):
    """Track geometry changes in both directions, even when totals and pad counts are identical."""
    def index(facts):
        objects = [item for kind in ("tracks", "vias", "zones") for item in facts[kind]]
        # `land` follows from the board edge and other items' holes: the pad itself did not change with it
        objects.extend({k: v for k, v in pad.items() if k != "land"}
                       for fp in facts["footprints"] for pad in fp["pads"])
        by_id = {item["id"]: item for item in objects}
        if len(by_id) != len(objects) or not all(by_id):
            raise ValueError("ambiguous copper object identifiers")
        return by_id
    before, after = index(base), index(new)
    changed = {}
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key), after.get(key)
        if a != b:
            for net in {obj.get("net") for obj in (a, b) if obj}:
                if net:
                    changed.setdefault(net, []).append(key)
    return changed


def _delta(base, new, affected):
    changes = {}
    old, current = base["per_net"], new["per_net"]
    for net in sorted(old.keys() | current.keys() | affected.keys()):
        before, after = old.get(net, {}), current.get(net, {})
        if before != after or net in affected:
            changes[net] = {"before": before, "after": after, "changed_objects": affected.get(net, [])}
    return changes


_ADVISORY = {"ground_returns", "reference_connectivity", "crossings", "critical_nets"}
_SHARED_MEASUREMENT_HOLDS = {"ordinary.error", "strict.error", "ordinary.schematic_parity",
                             "strict.schematic_parity"}


def _fronts(vectors, objectives):
    """In lexicographic order all potential dominators precede the dominated point.

    Rank equals one plus the longest dominance chain ending here. Keep one
    witness per row instead of a quadratic list of pairwise comparisons.
    """
    entries, fronts = {}, []
    work = vectors.get("work")
    for key in sorted(vectors, key=lambda k: (vectors[k], k)):
        vector = vectors[key]
        depth, witness = 1, None
        for other, row in entries.items():
            if row["rank"] < depth or vectors[other] == vector:
                continue
            if all(a <= b for a, b in zip(vectors[other], vector)):
                depth, witness = row["rank"] + 1, other
        entries[key] = {"rank": depth, "values": dict(zip(objectives, vector)), "dominated_by": witness,
                        "better_than_work": [k for k, a, b in zip(objectives, vector, work) if a < b] if work else None,
                        "worse_than_work": [k for k, a, b in zip(objectives, vector, work) if a > b] if work else None}
        if depth > len(fronts):
            fronts.append([])
        fronts[depth - 1].append(key)
    return {"fronts": [sorted(keys) for keys in fronts], "entries": entries}


def rank(baseline, observations, objectives):
    """Compare only like coverage. Missing optional policy evidence has its own review queue."""
    result = {"method": "pareto", "authority": "diagnostic", "automatic_selection": False,
              "objectives": [{"name": k, "direction": "minimize",
                              "unit": "mm" if k in ("track_length", "pad_distance_mm") else "count"}
                             for k in objectives], "groups": [], "excluded": [], "shared_measurements": []}
    groups, work, held_work = {}, None, None
    for row in [baseline, *observations]:
        key = "work" if row is baseline else f"{row['kind']}:{row['id']}"
        reasons = list(row.get("holds", []))
        if row is not baseline and row["state"] != "needs_review":
            reasons.extend([row["state"], *row["reasons"]])
        unverified = set(row.get("unverified", []))
        reasons.extend(sorted(unverified - _ADVISORY))
        values = tuple(row.get("totals", {}).get(k, row.get(k)) for k in objectives)
        for name, v in zip(objectives, values):
            if type(v) not in (int, float) or not math.isfinite(v) or v < 0:
                reasons.append(f"missing objective: {name}")
        if reasons:
            result["excluded"].append({"key": key, "reasons": reasons})
            # Keep the exclusion. An unchanged set of DRC identities permits
            # measurement comparisons only, never a recommendation or approval.
            if reasons != baseline.get("holds") or not set(reasons) <= _SHARED_MEASUREMENT_HOLDS:
                continue
            if row is baseline:
                held_work = values
                continue
            if held_work is None or not row.get("same_drc_identities"):
                continue
        elif row is baseline:
            work = values
            continue
        coverage = {**row["coverage"], "unverified": sorted(unverified)}
        if reasons:
            coverage["baseline_shared_holds"] = reasons
        signature = json.dumps(coverage, sort_keys=True)
        groups.setdefault(signature, {})[key] = values
    for signature, vectors in sorted(groups.items()):
        coverage = json.loads(signature)
        if coverage.get("baseline_shared_holds"):
            vectors["work"] = held_work
            result["shared_measurements"].append({**coverage, **_fronts(vectors, objectives),
                                                   "scope": "measurements_only"})
            continue
        if work:
            vectors["work"] = work
        result["groups"].append({**coverage, **_fronts(vectors, objectives),
                                 "scope": "measurements_only" if coverage["unverified"] else "diagnostic"})
    result["excluded"].sort(key=lambda item: item["key"])
    return result


def _holds(reports):
    """Never reward missing copper, including opens inherited from work or excluded by KiCad."""
    reasons = []
    for label, path in reports.items():
        raw = core.read_json(path)
        for category in ("unconnected_items", "schematic_parity"):
            if raw[category]:
                reasons.append(f"{label}.{category}")
        if any(v["severity"] == "error" and not v.get("excluded") for v in raw["violations"]):
            reasons.append(f"{label}.error")
        if label == "strict" and raw["ignored_checks"]:
            reasons.append("strict.ignored_checks")
    return reasons


def _pad_key(facts, ref):
    pad = _pad(facts, ref)
    return (pad.get("id"), pad.get("net")) if pad and pad.get("id") else None


# Facts fields that follow from project settings, the schematic or neighbouring items: they can change while the
# item's own copper does not.
_CONTEXT_FIELDS = {"netclass_clearance", "land", "outside_mm2", "pinfunction", "pintype"}


def _physical(value):
    if isinstance(value, dict):
        return {k: _physical(v) for k, v in value.items() if k not in _CONTEXT_FIELDS}
    return [_physical(v) for v in value] if isinstance(value, list) else value


def _other_sections(base_pro, copy_pro):
    """Names of the differing project settings that rule_relaxations does not compare; None: a file is not readable."""
    docs = [_load_pro(p, []) for p in (base_pro, copy_pro)]
    if None in docs:
        return None
    flat = [{name: value for key, part in doc.items() for name, value in (
        {f"{key}.{k}": v for k, v in part.items()} if key in ("board", "meta") and isinstance(part, dict)
        else {key: part}).items()} for doc in docs]
    return sorted(k for k in (flat[0].keys() | flat[1].keys()) - {"erc", "net_settings", "board.design_settings",
                                                                  "meta.version"} if flat[0].get(k) != flat[1].get(k))


def _netlist(run, sch, out):
    xml = core.fresh_output(out, run.path)
    rc, _, err, _ = core.run_cmd([core.KICAD_CLI, "sch", "export", "netlist", "--format", "kicadxml", "--output", xml,
                                  sch], timeout=600, log=out.with_suffix(".log"))
    if rc != 0 or not xml.is_file():
        raise ValueError(f"netlist export of {sch.name} failed (rc={rc}): {err.strip()[:200]}")
    return parse_netlist(xml)


def _logical(run, root, base, out):
    """Components and connections of the copy's schematic against work's, compared as in `kai edit --check`."""
    work = run.project_files()["sch"]
    copy = root / work.relative_to(run.tree())
    try:
        if problems := edit._confine_sheets(root, copy, run.meta["copied_dirs"], "staged"):
            raise ValueError(problems[0])
        if "netlist" not in base:
            base["netlist"] = _netlist(run, work, out.parent / "netlist-work.xml")
        return {"status": "evaluated",
                **diff_netlists(base["netlist"], _netlist(run, copy, out / "netlist-copy.xml"))}
    except (OSError, ValueError, ParseError) as exc:
        return {"status": "not_evaluated", "reason": str(exc)}


def context_diff(run, root, board, work_hashes, hashes):
    """Every input except `board` in which the project copy `root` differs from work, by class (check_inputs), with
    the KiCad checks that read it. `errors` names what could not be read: `read_by` is then incomplete."""
    found = {name: {"input": name, "class": check_inputs.input_class(name), "before": work_hashes.get(name),
                    "after": hashes.get(name), "read_by": []}
             for name in sorted(work_hashes.keys() | hashes.keys())
             if name != board and work_hashes.get(name) != hashes.get(name)}
    unread, errors = {}, []
    for operation in check_inputs.OPERATIONS:
        try:
            pair = [check_inputs.manifest(run, operation, tree) for tree in (run.tree(), root)]
        except (OSError, ValueError) as exc:
            errors.append(f"{operation} inputs cannot be read: {exc}")
            continue
        unread.update({(e["input"], e["reason"]): e for m in pair for e in m["unbound"]})
        for d in check_inputs.differences(*pair):
            if d["input"] == board:
                continue
            found.setdefault(d["input"], {**d, "read_by": []})["read_by"].append(operation)
            if d["class"] == "library":  # a check reads the files of a library through its table row
                paths = {rec["path"] for rec in (d["before"], d["after"]) if rec and rec.get("path")}
                for name, entry in found.items():
                    if operation not in entry["read_by"] and any(f"{name}/".startswith(f"{p}/") for p in paths):
                        entry["read_by"].append(operation)
    base, copy = ((pro, pro.with_suffix(".kicad_dru")) for pro in
                  ((tree / board).with_suffix(".kicad_pro") for tree in (run.tree(), root)))
    rules = None
    if found.keys() & {p.relative_to(run.tree()).as_posix() for p in base}:
        rules = {**rule_relaxations(*base, *copy), "other_sections": _other_sections(base[0], copy[0])}
    return {"schema": "kai.comparison-context/1", "equal": False, "inputs": list(found.values()),
            "unread": [unread[k] for k in sorted(unread)], "rules": rules, "errors": errors}


def _geometry(base, facts, pro, pair, same_settings):
    """(summary, per-net detail) of what can be measured on boards in different project contexts: copper and pads
    alone. No check result, and no net class or width field unless both use one .kicad_pro."""
    old, new = base["metrics"], compute_metrics(facts, pro)
    if not same_settings:
        old, new = ({**m, "per_net": {net: {k: v for k, v in rec.items() if k not in ("netclass", "min_width")}
                                      for net, rec in m["per_net"].items()}} for m in (old, new))
    before, after = _physical(base["facts"]), _physical(facts)
    changes = _delta(old, new, affected_objects(before, after))
    pads = [{pad["id"]: (f"{fp['ref']}.{pad['number']}", pad["net"]) for fp in f["footprints"] for pad in fp["pads"]}
            for f in (before, after)]
    moved = [{"pad": (pads[1].get(key) or pads[0][key])[0], "before": pads[0].get(key, (None, None))[1],
              "after": pads[1].get(key, (None, None))[1]} for key in sorted(pads[0].keys() | pads[1].keys())
             if pads[0].get(key, (None, None))[1] != pads[1].get(key, (None, None))[1]]
    other_pads = {net for m in moved for net in (m["before"], m["after"]) if net}
    same_pair = pair and all(_pad_key(facts, ref) and _pad_key(facts, ref) == _pad_key(base["facts"], ref)
                             for ref in pair)
    totals = {k: new["totals"][k] for k in ("track_length", "segments", "vias", "routed_nets", "per_layer_length")}
    summary = {"scope": "geometry_only", "authority": "diagnostic", "comparable_checks": False, "totals": totals,
               "delta": {k: round(totals[k] - old["totals"][k], 6) for k in ("track_length", "vias", "segments")},
               "changed_nets": sorted(changes), "pads_on_another_net": moved,
               "nets_without_comparison": sorted(other_pads),
               "pad_distance_mm": pad_distance(facts, pair) if same_pair else None,
               "not_comparable": ["drc", "strict_drc", "schematic_parity", "route_policy", "style",
                                  *([] if same_settings else ["netclass", "width"])]}
    return summary, {net: change for net, change in changes.items() if net not in other_pads}


def _measure_context(run, kind, name, base, work_hashes, hashes, out, pair, root, pcb, revision):
    """The row of a copy whose project files differ from work: always incomplete, so never ranked. Its geometry is
    shown under `context_measurements`, never in the fields that a ranked row has."""
    board = pcb.relative_to(root).as_posix()
    context = context_diff(run, root, board, work_hashes, hashes)
    names = sorted(k for k in hashes.keys() | work_hashes.keys() if k != board and hashes.get(k) != work_hashes.get(k))
    row = {"id": name, "kind": kind, "state": "incomplete",
           "reasons": ["different project context: " + ", ".join(names[:8])], "context": context}
    out.mkdir()
    context["logical"] = (_logical(run, root, base, out)
                          if any(e["class"] == "schematic" for e in context["inputs"]) else None)
    pro = run.project_files()["pro"]
    settings = pro.relative_to(run.tree()).as_posix()
    nets = None
    try:
        row["context_measurements"], nets = _geometry(
            base, board_facts(pcb, out / "facts.json"), pro, pair, hashes.get(settings) == work_hashes.get(settings))
    except (OSError, ValueError, SystemExit) as exc:
        row["context_measurements"] = None
        row["reasons"].append(f"board not measured: {exc if not isinstance(exc, SystemExit) else 'facts failed'}")
    route_source.check(run, revision)
    if _project_hashes(run, root) != hashes:
        raise ValueError("copy changed during measurement")
    core.write_json(out / "detail.json", {
        "schema": "kai.comparison-context-detail/1", "id": name, "kind": kind, "board": _artifact(run, pcb),
        "work_hashes": work_hashes, "copy_hashes": hashes, "context": context,
        "measurements": row["context_measurements"], "nets": nets})
    row["detail"] = _artifact(run, out / "detail.json")
    return row, (root, hashes, revision)


def _measure(run, kind, name, base, work_hashes, out, pair, *, overlay):
    root, pcb, revision, candidate = _source(run, kind, name)
    hashes = _project_hashes(run, root)
    pcb_key = pcb.relative_to(root).as_posix()
    changed = {k for k in hashes.keys() | work_hashes.keys() if hashes.get(k) != work_hashes.get(k)}
    # Do not silently measure layout improvement against different schematics, rules or libraries.
    if changed - {pcb_key}:
        return _measure_context(run, kind, name, base, work_hashes, hashes, out, pair, root, pcb, revision)
    if not changed:
        raise ValueError("no board change")
    out.mkdir()
    facts = board_facts(pcb, out / "facts.json")
    metrics = compute_metrics(facts, pcb.with_suffix(".kicad_pro"))
    checks = {}
    if candidate:
        targets = set(candidate.get("ripup_nets", []))
        protected = routing._protected(run, base["facts"], targets, set(candidate.get("excluded_nets", [])))
        checks.update(integrity=integrity(base["facts"], facts, protected, targets), targets=targets)
    else:
        checks["cand_root"] = root
    gate = acceptance_gate(run, out, cand_pcb=pcb, base_facts=base["facts"], cand_facts=facts,
                           strict=True, **checks)
    reports = {"ordinary": out / "drc-candidate.raw.json", "strict": out / "strict-drc-candidate.raw.json"}
    diffs = {label: drc_diff(base["reports"][label], path) for label, path in reports.items()}
    policy = gate["diagnostics"].get("route_policy", {})
    missing = [k for k in ("ground_returns", "reference_connectivity", "crossings")
               if not policy.get("checked") or not isinstance(policy.get(k), dict) or not policy[k]]
    if not base["classified"]:
        missing.append("critical_nets")
    distance = pad_distance(facts, pair)
    if pair and (distance is None or base["pad_distance_mm"] is None):
        missing.append("pad_distance")
    elif pair and any(not _pad_key(facts, ref) or _pad_key(facts, ref) != _pad_key(base["facts"], ref)
                      for ref in pair):
        missing.append("pad_identity")
    reasons = [*gate["blocking"], *gate["regressions"], *gate["route_findings"], *gate["board_findings"]]
    additions = {}
    for label, diff in diffs.items():
        additions[label] = None
        if not diff["ok"]:
            missing.append(f"{label}_drc_identity" if label == "strict" else "drc_identity")
            continue
        data = diff["data"]
        additions[label] = len(data["added"])
        if additions[label]:
            reasons.append(f"{additions[label]} new {label} DRC identities (including exclusions)")
        if data["ignored_checks"]["added"] or data["ignored_checks"]["removed"]:
            missing.append(f"{label}_checks_differ")
    if not gate.get("strict", {}).get("enabled"):
        missing.append("strict")
    holds = _holds(reports) if all(d["ok"] for d in diffs.values()) else []
    same_drc = all(d["ok"] and not d["data"]["added"] and not d["data"]["removed"] for d in diffs.values())
    if "ground_returns" not in missing and policy["ground_returns"].get("unreachable_at_start"):
        holds.append("unreachable ground return")
    ref = policy["reference_connectivity"] if "reference_connectivity" not in missing else {}
    if ref.get("existing"):
        holds.append("pre-existing disconnected reference")
    coverage = {"policy_sha256": policy.get("policy_sha256"), "groups": sorted(policy.get("groups", [])),
                "reference_nets": sorted(ref.get("nets", []))}
    # The shared profile hash does not cover extra sensitive groups supplied by grid jobs.
    if policy.get("checked"):
        groups = core.read_json(out / "route-checks.json", {}).get("groups")
        if not isinstance(groups, list) or sorted(g["id"] for g in groups) != coverage["groups"]:
            missing.append("sensitive_group_definitions")
        else:
            coverage["sensitive_groups_sha256"] = policy_sha256({"groups": groups})
    changes = _delta(base["metrics"], metrics, affected_objects(base["facts"], facts))
    critical = sorted(critical_set(run) & changes.keys())
    images = {"status": "skipped"}
    if overlay:
        from .comparison_overlay import render_overlay
        images = render_overlay(run, out, base["pcb"], pcb, diffs["ordinary"], pair, strict_diff=diffs["strict"])
    route_source.check(run, revision)
    if _project_hashes(run, root) != hashes:
        raise ValueError("copy changed during measurement")
    detail = {"schema": "kai.comparison-detail/1", "id": name, "kind": kind,
              "board": _artifact(run, pcb), "work_hashes": work_hashes, "copy_hashes": hashes,
              "drc_diff": diffs["ordinary"], "strict_drc_diff": diffs["strict"], "overlay": images,
              "checks": gate, "nets": changes, "critical_nets": critical, "holds": holds,
              "pads": {ref: _pad(facts, ref) for ref in pair or ()}, "unverified": missing}
    core.write_json(out / "detail.json", detail)
    totals = metrics["totals"]
    row = {"id": name, "kind": kind, "state": "blocked" if reasons else "needs_review",
           "reasons": reasons[:8], "unverified": missing, "drc_added": additions["ordinary"],
           "strict_drc_added": additions["strict"], "critical_nets": critical, "holds": holds,
           "same_drc_identities": same_drc,
           "coverage": coverage, "totals": totals, "overlay": images,
           "changed_net_count": len(changes), "pad_distance_mm": distance,
           "delta": {k: round(totals[k] - base["metrics"]["totals"][k], 6)
                     for k in ("track_length", "vias", "segments")},
           "detail": _artifact(run, out / "detail.json")}
    return row, (root, hashes, revision)


def explain(run, args):
    objectives = args.objective or ["track_length", "vias"] + (["pad_distance_mm"] if args.pads else [])
    if len(set(objectives)) != len(objectives):
        core.die("specify each --objective only once")
    if "pad_distance_mm" in objectives and not args.pads:
        core.die("--objective pad_distance_mm requires --pads")
    choices = _choices(run, args.candidates, args.edit)
    work = run.project_files()
    if not work["pcb"].is_file() or run.work_pcb_unjournaled():
        core.die("compare requires a current journaled work board")
    if edit._confine_sheets(run.tree(), work["sch"], run.meta["copied_dirs"], "work"):
        core.die("missing or unconfined work schematic")
    hashes = _project_hashes(run, run.tree())
    critical = core.read_json(run.path / "critical-nets.json", {})
    classified = isinstance(critical.get("nets"), dict) and not str(critical.get("status", "")).upper().startswith("PROPOSED")
    folder = run.reports / ("compare-" + secrets.token_hex(8))
    folder.mkdir(parents=True, exist_ok=False)
    facts = board_facts(work["pcb"], folder / "facts.json")
    metrics = compute_metrics(facts, work["pro"])
    run_drc(work["pcb"], folder, "work", strict_evidence=True)
    # A cached strict summary cannot recover raw UUIDs and violation locations.
    strict_drc(run, run.tree(), work["pcb"], "compare-work", folder, raise_also=strict_raise(run),
               strict_evidence=True)
    reports = {"ordinary": folder / "drc-work.raw.json", "strict": folder / "strict-drc-compare-work.raw.json"}
    base = {"facts": facts, "metrics": metrics, "pcb": work["pcb"], "reports": reports,
            "classified": classified, "pad_distance_mm": pad_distance(facts, args.pads)}
    observations, revisions = [], []
    for index, (kind, name) in enumerate(choices):
        try:
            row, revision = _measure(run, kind, name, base, hashes, folder / str(index), args.pads,
                                     overlay=not args.no_overlay)
            revisions.append(revision)
        except (OSError, ValueError) as exc:
            row = {"id": name, "kind": kind, "state": "incomplete", "reasons": [str(exc)]}
        observations.append(row)
    if _project_hashes(run, run.tree()) != hashes or core.read_json(run.path / "critical-nets.json", {}) != critical:
        core.die("work or critical nets changed during comparison: discard measurements and recheck")
    for root, expected, revision in revisions:
        if _project_hashes(run, root) != expected:
            core.die("copy changed during comparison: discard measurements and recheck")
        try:
            route_source.check(run, revision)
        except (OSError, ValueError) as exc:
            core.die(f"copy changed during comparison: {exc}")
    baseline = {"board": _artifact(run, work["pcb"]), "totals": metrics["totals"],
                "pad_distance_mm": base["pad_distance_mm"], "holds": _holds(reports)}
    result = {"schema": "kai.comparison/1", "authority": "diagnostic",
              "gate": export.gate_integrity(run)["status"], "pad_pair": args.pads,
              "baseline": baseline, "ranking": rank(baseline, observations, objectives),
              "alternatives": observations, "distance_model": "straight-line pad centers, not routed length",
              "report": (folder / "summary.json").relative_to(run.path).as_posix()}
    core.write_json(folder / "summary.json", result)
    core.print_json(result)
    return int(any(r["state"] == "incomplete" for r in observations))
