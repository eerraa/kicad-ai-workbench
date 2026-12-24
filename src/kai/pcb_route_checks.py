"""Routing-policy checks of the acceptance gate: sensitive crossings, ground returns and the grid engine's job file,
judged for every board change acceptance.acceptance_gate judges, from the run's effective routing policy
(kailib.pcb_route_spec.effective_policy: its profile's "routing" and the run's style).

Public API (acceptance.acceptance_gate is the caller; callers own the run lock):
  route_checks(run, out, *, cand_pcb, timeout=600) -> {"blocking", "findings", "diagnostics"}
      blocking: incomplete checks, reference-pad disconnections and grid changes beyond their job file;
      findings: new crossings and ground-return regressions, for the caller to decide (automatic adoption
      refuses them; `kai edit --apply` takes them only with the user's approval and records them);
      diagnostics: a summary; the details go to <out>/route-checks.json.
  crossing_rows(start, geometry, groups, *, rails=None) -> dict       new and existing crossing regions
  ground_return_rows(spec, before, after) -> (rows, findings)          two P7 results compared
  job_file_violations(resolved, changed, *, hashes, policy_hash) -> list   a grid candidate's changes
  job_file(run, cand_pcb) -> Path | None                                a grid candidate's route-jobs.json

The start is work/'s board. Both boards are extracted complete by KiCad (P2, both fill states,
pcb_build.extract_source) into a private tmp/ folder, removed afterwards (kept, and named, when a check could
not be completed). Everything is judged on the zones as KiCad refills them, as the gate's DRC does.
- New crossings. Per sensitive group (the policy's and, for a grid candidate, those its job file adds;
  pcb_route_spec.sensitive_groups), every enabled copper layer L and every net n that is neither one of its
  nets nor one of its reference nets: O(n, L) is the plan-view overlap of n's copper on L (every copper kind:
  pads, tracks, vias, zone fills, copper graphics) with the projection onto L of the group's copper (every
  kind) on the other copper layers (pcb_sensitive.overlaps; taking every L gives both layer directions). The
  criterion: area(O_changed(n, L) - buffer(O_start(n, L), t)) = 0 for every group, n and L, t the boards'
  extraction tolerance. Each positive-area piece of that difference is a new crossing region, reported with the
  copper items that meet it (the net's and the group's), whatever their UUIDs: a reroute that recreates an
  existing overlap exactly creates none. Overlap that stays or shrinks is an existing crossing: a deviation
  that is reported (its regions, which did not grow), never judged.
- Ground returns. The policy's ground_returns (a P7 query spec) on the start and on the changed board, with
  the registered native geodesic kernel only (core.native_kernel; without one the check is refused with the
  registration it needs, never run in Python): a target reachable at the start that becomes unreachable, or
  whose distance grows by more than the query's resolution (one raster cell, the model's resolution),
  regressed. No other threshold exists.
- Reference connectivity. Every sensitive group's reference_nets and the ground-return spec's net are
  checked with P5 on refilled copper including zone fills. Each work/ pad component must remain connected
  by pad UUID; existing splits are deviations, merges are legal, and padless islands are irrelevant.
  Missing or ambiguous relevant evidence blocks, as does a split, without an approval or allow-open escape.
  A selected routing edit remains the start for job/crossing checks, not a substitute for work/'s baseline.
- Report only: counts and areas, the actual crossing angle at the overlap site of every track pair inside a
  region, and, when the policy declares rails (a P6 rails spec), the rails at the P6 crossing sites
  (pcb_sensitive.crossings and rails), each labelled new when its track pair has a site in a region that grew.
- A grid candidate (candidates/<id>/candidate.json with engine "grid"): its resolved job file route-jobs.json
  must bind the current work/ board, project and rules and the current routing policy; every removed or
  changed pre-existing copper item (P4 removed, modified and metadata-only copper) must be on a job's remove
  list, and every added item must be a track or via of a job net. This is judged from the two boards,
  independently of the router's own delta checks; zone refills and pad/via flashing (P4 fill-only changes)
  follow from the routed copper and are not judged.
A check that cannot be completed (an invalid policy or job file, a failed extraction or comparison, a non-ok
diagnostic, no registered geodesic kernel) is a blocking reason, never a pass, and so is any other exception
raised inside the checks (named by its type): none reaches the caller, and the tmp/ folder, if any, is kept and
named.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import core, pcb_io
from .pcb_build import extract_source
from .pcb_contract import ContractError
from .pcb_connectivity import connectivity
from .pcb_diff import changed_copper, diff
from .pcb_geodesic import Budgets as GeodesicBudgets, geodesic
from .pcb_route_spec import effective_policy, policy_sha256, sensitive_groups, validate_jobs
from .pcb_sensitive import crossings, overlaps, rails as measure_rails
from .profiles import run_profile, run_style


SCHEMA = "kai.route-checks/1"
FILLS = "refilled"
EPS_MM = 1e-9  # float slack on distance comparisons; P7 distances are sums of cell steps
SHOWN = 3  # items described per message


class _Incomplete(Exception):
    """A check that could not be completed: a blocking reason, never a pass."""


def _failed(exc: Exception, temp: Path | None) -> str:
    """The blocking reason of checks that could not be completed: an incomplete check says why, any other
    exception is named by its type; `temp`, the private tmp/ folder while it holds files, is kept."""
    why = str(exc) if isinstance(exc, _Incomplete) else f"{type(exc).__name__}: {exc}"
    kept = "" if temp is None else f" (files kept in {temp})"
    return f"routing policy checks could not be completed: {why}{kept}"


def _error(result) -> str:
    error = result["errors"][0] if result["errors"] else {"path": "/", "reason": "not ok"}
    return f"{result['completeness']} at {error['path']}: {error['reason']}"


def _more(items) -> str:
    return "; ".join(items[:SHOWN]) + (f" (+{len(items) - SHOWN} more)" if len(items) > SHOWN else "")


# --------------------------------------------------------------------------
# grid candidates: the resolved job file
# --------------------------------------------------------------------------

def job_file(run, cand_pcb: Path) -> Path | None:
    """route-jobs.json of the grid candidate whose board cand_pcb is (candidates/<id>/, its candidate.json naming
    engine "grid"); None for any other board."""
    try:
        cid = Path(cand_pcb).relative_to(run.path / "candidates").parts[0]
    except ValueError:
        return None
    record = core.read_json(run.path / "candidates" / cid / "candidate.json") or {}
    return run.path / "candidates" / cid / "route-jobs.json" if record.get("engine") == "grid" else None


def job_file_violations(resolved: dict, changed: dict, *, hashes: dict, policy_hash: str) -> list:
    """Why a grid candidate's changes go beyond its resolved job file (a valid kai.route-jobs/1 file), or why that
    file does not bind work/'s current hashes and the run's routing policy hash; [] when nothing does. changed:
    P4's kai.pcb-changed-copper/1 selection from work/ to the candidate."""
    out = []
    for role in ("board", "project", "rules"):
        claim = resolved["input_hashes"][role]
        if (claim.lower() if claim else None) != hashes[role]:
            out.append(f"it was routed from another work/ {role} ({claim} there, {hashes[role]} now)")
    if resolved["policy_sha256"] != policy_hash:
        out.append(f"it was routed under another routing policy ({resolved['policy_sha256']} there, "
                   f"{policy_hash} now)")
    removable = {uid.lower() for job in resolved["jobs"] for uid in job.get("remove", [])}
    nets = {job["net"] for job in resolved["jobs"]}
    for cls in ("removed", "modified", "metadata_only"):
        for e in changed[cls]:
            if e["id"].lower() not in removable:
                what = f"{cls.replace('_', '-')} {e['kind']} item {e['id']}"
                out.append(what + (f" ({', '.join(e['aspects'])})" if e.get("aspects") else "")
                           + " is on no job's remove list")
    for e in changed["added"]:
        if e["kind"] not in ("tracks", "vias") or e["after"]["net"] not in nets:
            out.append(f"added {e['kind']} item {e['id']} on net {e['after']['net']!r} is not a track or via "
                       f"of a job net {sorted(nets)}")
    return out


# --------------------------------------------------------------------------
# sensitive crossings (P6) and their rails
# --------------------------------------------------------------------------

def _ref(ref):
    return {key: ref[key] for key in ("id", "net", "layer")}


def _sides(member):
    keep = ("status", "present_at_every_sample", "min_gap_mm", "min_width_mm", "min_width_is_lower_bound")
    return {"net": member["net"], "role": member["role"],
            "sides": {name: {key: side[key] for key in keep} for name, side in member["sides"].items()}}


def _row(where, region, sites):
    return {**where, **{key: region[key] for key in ("area_mm2", "pos", "bounds")},
            "aggressors": region["items"]["net"], "sensitive": region["items"]["group"],
            "sites": [{"sensitive": _ref(s["sensitive"]), "aggressor": _ref(s["aggressor"]),
                       **{key: s[key] for key in ("pos", "angle_deg", "area_mm2")}} for s in sites]}


def crossing_rows(start: dict, geometry: dict, groups: list, *, rails: dict | None = None) -> dict:
    """New and existing crossing regions of `groups` (sensitive groups {id, nets, reference_nets}) on canonical
    `geometry`, the changed board, relative to canonical `start`, both judged with zones as refilled (module
    docstring). rails: a P6 rails spec, or None. Returns {"new", "existing", "counts", "rails", "errors"}: new
    rows are the new crossing regions with the items meeting them and the angle sites of the region holding
    them, existing rows the regions that did not grow; errors say why the regions could not be computed
    (blocking); rails and their errors are report only."""
    out = {"new": [], "existing": [], "counts": {}, "errors": [],
           "rails": None if rails is None else {"sites": [], "errors": []}}
    if len(geometry["layers"]) < 2:  # one copper layer: no copper lies over another layer's
        return out
    spec = {"groups": [{"name": g["id"], "nets": g["nets"], "reference_nets": g["reference_nets"]} for g in groups],
            "layers": list(geometry["layers"])}
    result = overlaps(geometry, spec, fills=FILLS, base=start, base_fills=FILLS)
    if not result["ok"]:
        out["errors"].append(f"sensitive groups {[g['id'] for g in groups]}: {_error(result)}")
        return out
    pairs = {g["id"]: {"new": set(), "existing": set()} for g in groups}  # track pairs with a site per region kind
    for entry in result["data"]["overlaps"]:
        where = {key: entry[key] for key in ("group", "net", "layer")}
        for piece in entry["new_regions"]:
            holder = entry["regions"][piece["region"]] if piece["region"] is not None else {"sites": []}
            out["new"].append(_row(where, piece, holder["sites"]))
        for region in entry["regions"]:
            if not region["grown"]:
                out["existing"].append(_row(where, region, region["sites"]))
            pairs[entry["group"]]["new" if region["grown"] else "existing"].update(
                (s["sensitive"]["id"].lower(), s["aggressor"]["id"].lower()) for s in region["sites"])
    for g in groups:
        out["counts"][g["id"]] = {kind: {"regions": sum(r["group"] == g["id"] for r in out[kind]),
                                         "area_mm2": sum(r["area_mm2"] for r in out[kind] if r["group"] == g["id"])}
                                  for kind in ("new", "existing")}
    if rails is None:
        return out
    for g in groups:
        if not pairs[g["id"]]["new"] and not pairs[g["id"]]["existing"]:
            continue
        spec = {"groups": [{"name": g["id"], "nets": g["nets"]}], "layers": list(geometry["layers"]),
                "exclude_nets": g["reference_nets"]}
        found = crossings(geometry, spec)
        measured = measure_rails(geometry, found, rails) if found["ok"] else found
        if not measured["ok"]:
            out["rails"]["errors"].append(f"sensitive group {g['id']!r}: {_error(measured)}")
            continue
        for site in measured["data"]["sites"]:
            pair = (site["sensitive"]["id"].lower(), site["aggressor"]["id"].lower())
            kind = next((k for k in ("new", "existing") if pair in pairs[g["id"]][k]), None)
            if kind is not None:
                out["rails"]["sites"].append({
                    "group": g["id"], "crossing": kind, "pos": site["pos"], "angle_deg": site["angle_deg"],
                    "sensitive": site["sensitive"]["id"], "aggressor": site["aggressor"]["id"],
                    "exterior_ok": site["exterior_ok"], "members": [_sides(m) for m in site["members"]]})
    return out


KIND = {"tracks": "track", "vias": "via", "pads": "pad", "zones": "zone", "copper_graphics": "copper graphic"}


def _crossing(row) -> str:
    x, y = row["pos"]
    aggressors = ", ".join(f"{KIND[i['kind']]} {i['id']}" for i in row["aggressors"])
    sensitive = ", ".join(f"{i['net']} {i['layer']} {KIND[i['kind']]} {i['id']}" for i in row["sensitive"])
    return (f"{row['net'] or 'no-net'} {row['layer']} {aggressors} over {sensitive}: {row['area_mm2']:.4f} mm2 "
            f"at ({x:.3f}, {y:.3f})")


# --------------------------------------------------------------------------
# ground returns (P7)
# --------------------------------------------------------------------------

def ground_return_rows(spec: dict, before: dict, after: dict) -> tuple:
    """(rows, findings): every declared target of `spec` (a P7 query spec) with its result on the start
    (`before`) and on the changed board (`after`), the data of successful kai.pcb-geodesic/1 results of that
    spec, and a verdict; findings for the targets that became unreachable or grew by more than the spec's
    resolution."""
    resolution, rows, findings = spec["resolution"], [], []
    for qi, (q0, q1) in enumerate(zip(before["queries"], after["queries"])):
        for ti, (t0, t1) in enumerate(zip(q0["targets"], q1["targets"])):
            d0, d1 = t0["distance_mm"], t1["distance_mm"]
            if d0 is None:
                verdict = "unreachable_at_start" if d1 is None else "now_reachable"
            elif d1 is None:
                verdict = "unreachable"
            elif d1 - d0 > resolution + EPS_MM:
                verdict = "worse"
            elif d0 - d1 > resolution + EPS_MM:
                verdict = "better"
            else:
                verdict = "unchanged"
            rows.append({"query": qi, "target": ti, "selector": t0["selector"], "verdict": verdict,
                         "start": {key: t0[key] for key in ("pad_uuid", "status", "distance_mm")},
                         "changed": {key: t1[key] for key in ("pad_uuid", "status", "distance_mm")}})
            where = f"ground return {qi}/{json.dumps(t0['selector'], sort_keys=True)}"
            if verdict == "unreachable":
                findings.append(f"{where} becomes unreachable ({d0:g} mm at the start, {t1['status']} after)")
            elif verdict == "worse":
                findings.append(f"{where} grows {d0:g} -> {d1:g} mm, more than the model's resolution "
                                f"{resolution:g} mm")
    return rows, findings


# --------------------------------------------------------------------------
# the checks of one board change
# --------------------------------------------------------------------------

CLASSES = ("added", "removed", "modified", "fill_only", "metadata_only")


def _extract(run, board: Path, folder: Path, timeout, role):
    try:
        hashes = pcb_io.input_hashes(run, board)
        folder.mkdir()
        _, path, geometry = extract_source(run, board, hashes, folder, timeout, fills="both")
    except ContractError as exc:
        raise _Incomplete(f"the {role} board could not be extracted ({exc.path}: {exc.reason})") from None
    return hashes, path, geometry


def _geodesic(run, path: Path, spec, backend, role):
    # The input is this command's own extraction: its size is no reason to refuse it.
    budgets = GeodesicBudgets(max_input_bytes=max(GeodesicBudgets().max_input_bytes, path.stat().st_size))
    result = geodesic(path, spec, run=run, backend=backend, budgets=budgets)
    if not result["ok"]:
        raise _Incomplete(f"the ground returns of the {role} board could not be computed: {_error(result)}")
    return result["data"]


def reference_connectivity_rows(before: dict, after: dict, nets: list) -> dict:
    """Preserve each baseline pad equivalence class, not the component count or padless islands."""
    out = {"nets": nets, "before": None, "after": None, "existing": [], "splits": [], "errors": []}
    memberships = {}
    for role, geometry in (("before", before), ("after", after)):
        result = out[role] = connectivity(geometry, fills=FILLS, zone_fills=True, nets=nets)
        if not result["ok"] or result["completeness"] != "complete":
            out["errors"].append(f"reference connectivity {role}: {_error(result)}")
            continue
        memberships[role] = {}
        for net in nets:
            rows = result["data"]["nets"][net]
            members = {}
            for component in rows["components"]:
                for pad in component["pads"]:
                    members.setdefault(pad["id"].lower(), []).append((component["index"], pad))
            memberships[role][net] = members
            for pad in geometry["pads"]:
                if pad["net"] != net:
                    continue
                found = members.get(pad["id"].lower(), [])
                if len(found) != 1 or not found[0][1]["ref"]:
                    out["errors"].append(
                        f"reference connectivity {role}: net {net!r} pad {pad['id']} "
                        f"has missing or ambiguous pad/component evidence ({len(found)} components)")
    if out["errors"]:
        return out
    for net in nets:
        baseline = out["before"]["data"]["nets"][net]
        components = [c for c in baseline["components"] if c["pads"]]
        if len(components) > 1:
            out["existing"].append({"net": net, "components": [
                {"index": c["index"], "pads": c["pads"]} for c in components]})
        for component in components:
            partitions = {}
            for pad in component["pads"]:
                found = memberships["after"][net].get(pad["id"].lower(), [])
                if len(found) != 1:
                    out["errors"].append(
                        f"reference connectivity after: net {net!r} pad {pad['ref']}.{pad['number']} "
                        f"[{pad['id']}] is missing or no longer uniquely connected on its baseline net")
                    continue
                partitions.setdefault(found[0][0], []).append(pad)
            if len(partitions) > 1:
                out["splits"].append({"net": net, "baseline_component": component["index"],
                                      "pads": component["pads"],
                                      "after_components": [{"index": index, "pads": pads}
                                                           for index, pads in sorted(partitions.items())]})
    return out


def _reference_split(row):
    def pads(entries):
        return _more([f"{p['ref']}.{p['number']} [{p['id']}]" for p in entries])
    return (f"reference connectivity: net {row['net']!r} baseline-connected pads split: "
            + " | ".join(pads(c["pads"]) for c in row["after_components"]))


def _evaluate(run, temp, cand_pcb, timeout, plan, detail, blocking, findings):
    start_hashes, start_path, start = _extract(run, plan.get("start_pcb") or run.project_files("work")["pcb"],
                                               temp / "start", timeout, "start (selected project)")
    _, cand_path, cand = _extract(run, cand_pcb, temp / "changed", timeout, "changed")
    detail["boards"] = {"start": start["provenance"]["input_hashes"], "changed": cand["provenance"]["input_hashes"]}
    reference_nets = sorted({net for group in plan["groups"] for net in group["reference_nets"]}
                            | ({plan["ground_returns"]["net"]} if plan["ground_returns"] is not None else set()))
    if reference_nets:
        baseline = start
        work_pcb = run.project_files("work")["pcb"]
        if plan.get("start_pcb") is not None and Path(plan["start_pcb"]).resolve() != work_pcb.resolve():
            # Job/crossing provenance stays bound to the selected edit; adoption must still preserve work/.
            _, _, baseline = _extract(run, work_pcb, temp / "reference-baseline", timeout, "reference baseline (work/)")
            detail["boards"]["reference_baseline"] = baseline["provenance"]["input_hashes"]
        rows = detail["reference_connectivity"] = reference_connectivity_rows(baseline, cand, reference_nets)
        blocking += rows["errors"]
        blocking += [_reference_split(row) for row in rows["splits"]]
    if plan["resolved"] is not None:
        compared = diff(start, cand, base_fills=FILLS, new_fills=FILLS)
        if not compared["ok"]:
            raise _Incomplete(f"the boards could not be compared (P4): {_error(compared)}")
        changed = changed_copper(compared)
        detail["changed_copper"] = {cls: [{"kind": e["kind"], "id": e["id"]} for e in changed[cls]]
                                    for cls in CLASSES}
        violations = job_file_violations(plan["resolved"], changed, hashes=start_hashes,
                                         policy_hash=plan["policy_sha256"])
        detail["job_file_check"] = {"violations": violations}
        if violations:
            blocking.append(f"routing policy: grid candidate changes beyond its resolved job file {plan['job_file']}: "
                            + _more(violations))
    if plan["groups"]:
        rows = detail["crossings"] = crossing_rows(start, cand, plan["groups"], rails=plan["rails"])
        if rows["errors"]:
            raise _Incomplete("sensitive crossings: " + _more(rows["errors"]))
        for group in plan["groups"]:
            new = [_crossing(r) for r in rows["new"] if r["group"] == group["id"]]
            if new:
                findings.append(f"{len(new)} new crossing region(s) of sensitive group {group['id']!r} (automated "
                                "routing creates none): " + _more(new))
    if plan["ground_returns"] is not None and plan["backend"] is not None:
        spec = plan["ground_returns"]
        before = _geodesic(run, start_path, spec, plan["backend"], "start (work/)")
        after = _geodesic(run, cand_path, spec, plan["backend"], "changed")
        rows, found = ground_return_rows(spec, before, after)
        detail["ground_returns"] = {"model": before["model"], "resolution": spec["resolution"],
                                    "backend": after["backend"], "rows": rows}
        findings += found


def _summary(detail) -> dict:
    out = {}
    if "reference_connectivity" in detail:
        rows = detail["reference_connectivity"]
        out["reference_connectivity"] = {"nets": rows["nets"], "splits": len(rows["splits"]),
                                         "existing": len(rows["existing"]), "errors": rows["errors"]}
    if "changed_copper" in detail:
        out["changed_copper"] = {cls: len(items) for cls, items in detail["changed_copper"].items()}
    if "job_file_check" in detail:
        out["job_file_violations"] = len(detail["job_file_check"]["violations"])
    if "crossings" in detail:
        rows = detail["crossings"]
        out["crossings"] = {"new": len(rows["new"]), "existing": len(rows["existing"]), "by_group": rows["counts"]}
        if rows["rails"] is not None:
            out["rails"] = {"sites": len(rows["rails"]["sites"]), "errors": rows["rails"]["errors"]}
    if "ground_returns" in detail:
        verdicts = {}
        for row in detail["ground_returns"]["rows"]:
            verdicts[row["verdict"]] = verdicts.get(row["verdict"], 0) + 1
        out["ground_returns"] = verdicts
    return out


def route_checks(run, out: Path, *, cand_pcb: Path, timeout: float = 600, source_revision=None) -> dict:
    """The routing-policy checks of the change that would replace work/'s board with cand_pcb (module
    docstring). Writes <out>/route-checks.json whenever the policy or a grid job file asks for any check. No
    exception leaves it: any failure inside the checks is a blocking reason, its tmp/ folder kept and named."""
    res = {"blocking": [], "findings": [], "diagnostics": {"schema": SCHEMA, "checked": False}}
    kept = {"temp": None}  # the private tmp/ folder while it holds files
    try:
        _route_checks(run, out, cand_pcb, timeout, res, kept, source_revision)
        if source_revision is not None:
            from . import route_source
            route_source.check(run, source_revision)
    except Exception as exc:  # whatever raised it: blocking as an incomplete check is, never a traceback or a pass
        res["blocking"].append(_failed(exc, kept["temp"]))
    return res


def _route_checks(run, out, cand_pcb, timeout, res, kept, source_revision=None):
    blocking, findings, summary = res["blocking"], res["findings"], res["diagnostics"]
    try:
        effective = effective_policy(run_profile(run), run_style(run))
    except ContractError as exc:
        blocking.append(f"routing policy: the run profile's \"routing\" is invalid at {exc.path}: {exc.reason}")
        return
    plan = {"policy_sha256": policy_sha256(effective), "job_file": None, "resolved": None, "backend": None,
            "ground_returns": effective["policy"].get("ground_returns"), "rails": effective["policy"].get("rails")}
    if source_revision is not None:
        from . import route_source
        route_source.check(run, source_revision)
        _, plan["start_pcb"], _ = route_source.select(run, source_revision["selector"])
    jobs = job_file(run, cand_pcb)
    if jobs is not None:
        plan["job_file"] = str(jobs)
        try:
            plan["resolved"] = validate_jobs(core.read_json(jobs, {}))
        except ContractError as exc:
            blocking.append(f"routing policy: the grid candidate's resolved job file {jobs} is missing or invalid "
                            f"at {exc.path or '/'}: {exc.reason}")
            return
        except ValueError as exc:
            blocking.append(f"routing policy: the grid candidate's resolved job file {jobs} is unreadable ({exc})")
            return
    plan["groups"] = sensitive_groups(effective, plan["resolved"] or {})
    summary.update(policy_sha256=plan["policy_sha256"], groups=[g["id"] for g in plan["groups"]],
                   ground_returns=plan["ground_returns"] is not None, rails=plan["rails"] is not None,
                   job_file=plan["job_file"])
    if not plan["groups"] and plan["ground_returns"] is None and plan["resolved"] is None:
        return
    if plan["ground_returns"] is not None:
        try:
            plan["backend"] = core.native_kernel("geodesic")
        except core.NativeKernelError as exc:
            blocking.append("routing policy: the ground-return check runs only on the registered native geodesic "
                            f"kernel (no Python fallback): {exc}")
    detail = {"schema": SCHEMA, **{k: plan[k] for k in ("policy_sha256", "job_file", "groups")},
              "declared": {k: plan[k] for k in ("ground_returns", "rails")}, "warnings": []}
    temp = kept["temp"] = pcb_io.allocate_temp(run, "route-checks")
    try:
        _evaluate(run, temp, cand_pcb, timeout, plan, detail, blocking, findings)
    except Exception as exc:  # an incomplete check or any other failure: blocking, what was found still reported
        blocking.append(_failed(exc, temp))
    else:
        try:
            core.remove_tree(temp, run.path)
            kept["temp"] = None
        except (OSError, ValueError) as exc:  # the checks are complete; a leftover tmp/ folder never undoes them
            detail["warnings"].append(f"temporary files were not removed ({exc}); remove {temp} by hand")
    detail.update(blocking=blocking, findings=findings)
    report = out / "route-checks.json"
    core.write_json(report, detail)
    summary.update(checked=True, report=str(report), **_summary(detail), warnings=detail["warnings"])
