"""Routing candidates: route, refine, reevaluate, compare, baseline record and inefficiency scan."""
from __future__ import annotations

import os
import re
import sys
from collections import Counter
from pathlib import Path

from .core import (
    FREEROUTING, FREEROUTING_HOME, FREEROUTING_PRIVACY, KICAD_PY, OPS, copy_file, die, fresh_output,
    give_result, inside_unlinked, last_json, now, print_json, read_json, run_cmd, sha256_file, write_bytes,
    write_json,
)
from .run import Run, _copy_tree, _walk
from .check_inputs import differences, digest, key as check_key, manifest, read_record, run_manifest, same_inputs
from .project import inputs_unchanged
from .board import (
    FACTS_SCHEMA, arc_nets, board_facts, completed_drc_report, compute_metrics, critical_set, integrity, load_facts,
    run_drc,
)
from .dsn import dsn_exclude_nets, dsn_hole_clearances, dsn_set_snap_angle
from .profiles import run_style
from .style import check as style_check, describe as describe_style, jogs


# --------------------------------------------------------------------------
# routing candidates
# --------------------------------------------------------------------------

CANDIDATE_ID_RE = re.compile(r"[A-Za-z0-9_.-]+")  # what _next_candidate_id produces
# Freerouting's own job_timeout ends this long before kai's timeout kills the process.
FREEROUTING_TIMEOUT_MARGIN_S = 60


def candidate_paths(run: Run, cand: dict) -> tuple[Path, Path]:
    """(folder, PCB) of a stored candidate, derived from the run layout, never from the paths in candidate.json.

    The folder is <run>/candidates/<id> and the PCB sits at the mirrored project path inside it; a link or
    junction on the way to either is refused.
    """
    cid = str(cand.get("id", ""))
    cand_dir = run.path / "candidates" / cid
    if (not CANDIDATE_ID_RE.fullmatch(cid) or not cid.strip(".") or not inside_unlinked(cand_dir, run.path)
            or not cand_dir.is_dir()):
        die(f"candidate id {cid!r} does not name a folder under {run.path / 'candidates'}")
    pcb = cand_dir / "project" / run.meta["project_rel_dir"] / f"{run.meta['project_name']}.kicad_pcb"
    if not inside_unlinked(pcb, cand_dir) or not pcb.is_file():
        die(f"candidate {cid}: no board at {pcb} inside its folder (or a link/junction on the way)")
    return cand_dir, pcb


def _next_candidate_id(run: Run, engine: str, label: str) -> str:
    """A candidate id whose folder does not exist yet (a name already present, of any kind, is skipped): a
    candidate folder is always new, created with exist_ok=False."""
    cdir = run.path / "candidates"
    n = len([d for d in cdir.iterdir() if d.is_dir()]) + 1 if cdir.exists() else 1
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", label or "run")
    while os.path.lexists(cdir / f"{n:03d}-{engine}-{safe}"):
        n += 1
    return f"{n:03d}-{engine}-{safe}"


def _mirror_project(run: Run, dest_root: Path) -> dict:
    """Candidate = copy of the work project (schematic etc.) so DRC parity works."""
    for rel in run.meta["copied_dirs"]:
        _copy_tree(run.tree("work") / rel, dest_root / rel, extra_exclude=frozenset({"datasheets"}))
    base = dest_root / run.meta["project_rel_dir"]
    name = run.meta["project_name"]
    return {"dir": base, "pcb": base / f"{name}.kicad_pcb", "pro": base / f"{name}.kicad_pro"}


CLEANUP_WARNING_TYPES = {"via_dangling", "track_dangling"}


def cmd_refine(a) -> int:
    """Derive a candidate with router debris removed (deterministic post-processing).

    Removes, iteratively, router-added tracks/vias that KiCad DRC reports as
    dangling or that take part in an error-level violation. Copper that existed
    before routing (protected by KIID) is never removed; affected nets simply stay
    unrouted for a later targeted re-route.
    """
    run = Run.resolve(a.run)
    src = _load_candidates(run, [a.candidate])
    if not src:
        die(f"candidate not found: {a.candidate}")
    src = src[0]
    if src.get("source_revision") or src.get("derived_edit"):
        die("refine is unsupported for edit-derived candidates; route the unapplied derived edit through --board edit:<label>")
    src_dir, src_pcb = candidate_paths(run, src)
    base_facts = read_json(src_dir / "_route" / "base-facts.json")
    protected_ids = {t["id"] for t in base_facts["tracks"]} | {v["id"] for v in base_facts["vias"]}
    # A refined candidate is the refine pass's own result, not its source engine's: a grid candidate's job file
    # (which acceptance holds a "grid" candidate to) does not describe what refine removed.
    cid = _next_candidate_id(run, "refine", f"of-{src['id'][:3]}")
    cand_dir = run.path / "candidates" / cid
    cand_dir.mkdir(parents=True)  # a new folder: refused if the id is taken
    (cand_dir / "_route").mkdir()
    _copy_tree(src_dir / "project", cand_dir / "project")  # links in the source candidate are not followed
    copy_file(src_dir / "_route" / "base-facts.json", cand_dir / "_route" / "base-facts.json")
    pcb = cand_dir / "project" / src_pcb.relative_to(src_dir / "project")
    write_json(cand_dir / "_route" / "protect.json", sorted(protected_ids))
    history = []
    for i in range(a.max_iter):
        # remove-items rewrites the board in place: it must stay a plain file of the candidate (no link, no other
        # hard link), as _copy_tree just made it
        fresh_output(pcb, run.path, keep=True)
        run_drc(pcb, cand_dir / "_route", f"refine{i}")
        raw = read_json(cand_dir / "_route" / f"drc-refine{i}.raw.json")
        targets = set()
        for v in raw.get("violations", []):
            if v.get("excluded"):
                continue
            if v.get("type") in CLEANUP_WARNING_TYPES or v.get("severity") == "error":
                targets |= {it.get("uuid") for it in v.get("items", []) if it.get("uuid")}
        targets -= protected_ids
        if not targets:
            break
        write_json(cand_dir / "_route" / f"remove{i}.json", sorted(targets))
        from .kicad_backend import get_backend
        rm_res = get_backend().remove_items(
            pcb, pcb, cand_dir / "_route" / f"remove{i}.json",
            cand_dir / "_route" / "protect.json", timeout=600, runner=run_cmd,
        )
        res = rm_res.payload or {}
        history.append(res)
        if rm_res.returncode != 0 or not res.get("removed"):
            break
    ripped = set(src.get("ripup_nets", []))
    protected = (set(base_facts["nets"]) - ripped) if ripped else (set(src.get("excluded_nets", [])) & critical_set(run))
    record = {"id": cid, "dir": str(cand_dir), "engine": "refine", "label": f"refine of {src['id']}",
              "created": now(), "refined_from": src["id"], "source_pcb": src["source_pcb"],
              "source_pcb_sha256": src.get("source_pcb_sha256"),
              "ripup_nets": src.get("ripup_nets", []), "excluded_nets": src.get("excluded_nets", []),
              "route": {"ok": True, "seconds": 0, "refine_passes": history,
                        "removed_items": sum(h.get("removed", 0) for h in history)},
              "pcb": str(pcb), "gate": run.meta.get("gate", {}).get("status")}
    record["evaluation"] = evaluate_candidate(run, cand_dir, pcb, pcb.with_suffix(".kicad_pro"), base_facts,
                                              protected, ripped)
    write_json(cand_dir / "candidate.json", record)
    run.journal("refine", id=cid, source=src["id"], removed=record["route"]["removed_items"])
    print_json({"id": cid, "removed_items": record["route"]["removed_items"], "passes": history,
                "evaluation": {k: v for k, v in record["evaluation"].items() if k != "integrity"},
                "integrity_ok": record["evaluation"]["integrity"]["ok"]})
    return 0


def cmd_reevaluate(a) -> int:
    """Re-run a candidate's evaluation against the CURRENT work project files.

    Needed after the schematic copy is edited: parity is judged against the
    schematic, so a candidate mirrored earlier would otherwise be compared with
    a different schematic than the baseline.
    """
    run = Run.resolve(a.run)
    cand = _load_candidates(run, [a.candidate])
    if not cand:
        die(f"candidate not found: {a.candidate}")
    cand = cand[0]
    if cand.get("source_revision") or cand.get("derived_edit"):
        die("reevaluate is unsupported for edit-derived candidates: it would refresh from work; use kai edit <run> <derived-edit> --check")
    cand_dir, pcb = candidate_paths(run, cand)  # never the "dir"/"pcb" stored in candidate.json
    links = []
    for _ in _walk(cand_dir / "project", links):
        pass
    if links:
        die(f"links/junctions inside {cand_dir / 'project'}: {[str(p) for p in links[:5]]}; refusing to write there")
    keep = pcb.read_bytes()
    work_dru = run.project_files("work")["pro"].with_suffix(".kicad_dru")
    cand_dru = pcb.with_suffix(".kicad_dru")
    if not work_dru.is_file() and cand_dru.is_file() and inside_unlinked(cand_dru, cand_dir):
        cand_dru.unlink()
    _mirror_project(run, cand_dir / "project")
    write_bytes(pcb, keep)  # the mirror refreshed every project file; restore the routed board
    base_facts = read_json(cand_dir / "_route" / "base-facts.json")
    ripped = set(cand.get("ripup_nets", []))
    protected = (set(base_facts["nets"]) - ripped) if ripped else (set(cand.get("excluded_nets", [])) & critical_set(run))
    cand["evaluation"] = evaluate_candidate(run, cand_dir, pcb, pcb.with_suffix(".kicad_pro"), base_facts,
                                            protected, ripped)
    cand["reevaluated"] = now()
    write_json(cand_dir / "candidate.json", cand)
    run.journal("reevaluate", id=cand["id"])
    print_json({"id": cand["id"], "evaluation": {k: v for k, v in cand["evaluation"].items() if k != "integrity"},
                "integrity_ok": cand["evaluation"]["integrity"]["ok"]})
    return 0


def route_angle(run: Run, a) -> tuple[int | None, str | None]:
    """DSN snap angle of a route and where it came from: --angle, else the run profile's style angle, else none (the
    DSN states no angle and Freerouting routes at 45 degrees, as before routing styles existed)."""
    if a.angle:
        return a.angle, "--angle"
    style = run_style(run)
    return (style["angle"], "profile style") if style else (None, None)


def _route_freerouting(run, src_pcb, out_pcb, work, ripup, exclude, a, fanout: bool | None = None) -> dict:
    """fanout: None leaves Freerouting's SMD fan-out stage at its default (on); True/False sets it."""
    # every file kicad_ops and Freerouting write here is a new file (fresh_output: no link, old entry removed)
    prepared, dsn, ses, locks, result_json = (
        fresh_output(work / n, run.path) for n in ("prepared.kicad_pcb", "board.dsn", "board.ses", "locks.json",
                                                   "freerouting-result.json"))
    from .kicad_backend import get_backend
    prep_res = get_backend().prepare_dsn(
        src_pcb, prepared, dsn, locks,
        ripup_nets=",".join(sorted(ripup)), lock_others=True,
        timeout=600, log=work / "prepare.log", runner=run_cmd,
    )
    if prep_res.returncode != 0:
        return {"ok": False, "error": f"prepare failed: {prep_res.stderr.strip()[-400:]}"}
    copy_file(dsn, work / "board.exported.dsn")
    holes = read_json(locks)["holes"]
    try:
        hole_rules = dsn_hole_clearances(dsn, holes)
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": f"hole clearance export failed: {exc}"}
    base = read_json(work / "base-facts.json", {})
    zone_nets = {z["net"] for z in base.get("zones", []) if z["net"] and not z["keepout"]}
    all_nets = set(base.get("nets", []))
    if ripup:
        # Partial re-route: Freerouting may touch only the ripped nets.
        excl = dsn_exclude_nets(dsn, only=ripup, keep_as_class=zone_nets)
        forbidden = all_nets - ripup
    elif exclude:
        excl = dsn_exclude_nets(dsn, exclude=exclude, keep_as_class=zone_nets)
        forbidden = set(exclude)
    else:
        excl, forbidden = {"classes": {}}, set()
    angle, angle_from = route_angle(run, a)
    if angle:
        dsn_set_snap_angle(dsn, angle)
    write_json(work / "forbidden-nets.json", sorted(forbidden))
    FREEROUTING_HOME.mkdir(parents=True, exist_ok=True)
    cmd = FREEROUTING + ["-de", dsn, "-do", ses, f"--router.autorouter.max_passes={a.passes}",
                         *FREEROUTING_PRIVACY, f"--user_data_path={FREEROUTING_HOME}",
                         f"--logging.file.location={work}"]
    # With its built-in default, Freerouting silently caps copper-to-edge clearance
    # to the closest pin's gap (0 mm when a pad touches Edge.Cuts). Pass the
    # project's own minimum so the router honours the same rule KiCad DRC checks.
    edge_mm = (read_json(src_pcb.with_suffix(".kicad_pro"), {}).get("board", {})
               .get("design_settings", {}).get("rules", {}).get("min_copper_edge_clearance"))
    if edge_mm is not None:
        cmd += [f"--router.copper_to_edge_clearance_um={float(edge_mm) * 1000:g}"]
    # Automatic neck-down thins traces below the board's minimum width at
    # fine-pitch pads (0.10-0.12 mm vs 0.15 mm min on this project).
    cmd += ["--router.automatic_neckdown=false",
            f"--router.hole_clearance_um={holes['minimum'] * 1000:g}",
            "--router.clearance_tolerance_um=0"]
    if fanout is not None:  # router.fanout.enabled (Freerouting 2.5.0 RouterSettings)
        cmd += [f"--router.fanout.enabled={'true' if fanout else 'false'}"]
    if a.threads:
        cmd += ["-mt", a.threads]
    if excl["classes"]:
        cmd += [f"--router.autorouter.ignore_net_classes={','.join(excl['classes'])}"]
    # router.job_timeout (Freerouting 2.5.0 docs/settings.md): one wall-clock budget for fanout,
    # autorouting and optimisation together, as HH:MM:SS (TextManager.parseTimespanString; a value
    # it cannot parse means no limit). It ends FREEROUTING_TIMEOUT_MARGIN_S before kai's own timeout
    # kills the process, leaving time for the scheduler and session writer. This is cooperative,
    # not a hard deadline; run_cmd still bounds the Java process. The reference-board reproduction exited
    # TIMED_OUT with a usable partial SES (195.1 s with a 180 s job / 240 s process budget).
    # router.result_json: "a machine-readable routing result manifest written at the end of a
    # headless -de/-do run" (settings.md); kept in the candidate record as the router's own result.
    job_s = max(int(a.timeout) - FREEROUTING_TIMEOUT_MARGIN_S, int(a.timeout) // 2, 1)
    cmd += [f"--router.job_timeout={_timespan(job_s)}", f"--router.result_json={result_json}"]
    rc, out, err, secs = run_cmd(cmd, cwd=work, timeout=a.timeout, log=work / "freerouting.log")
    router = {"router_rc": rc, "job_timeout": _timespan(job_s), "router_result": _router_result(result_json),
              "snap_angle": angle, "snap_angle_from": angle_from, "fanout": fanout,
              "hole_clearances": hole_rules}
    if not ses.exists():
        return {"ok": False, "error": f"freerouting produced no session (rc={rc})", "seconds": secs, **router}
    imp_res = get_backend().import_ses(
        prepared, ses, fresh_output(out_pcb, run.path, keep=True),
        locks=locks, strip_new_copper_nets_file=work / "forbidden-nets.json",
        timeout=600, log=work / "import.log", runner=run_cmd,
    )
    if imp_res.returncode != 0:
        return {"ok": False, "error": f"SES import failed: {imp_res.stderr.strip()[-400:]}", "seconds": secs, **router}
    imported = imp_res.payload or {}
    return {"ok": True, "seconds": round(secs, 1), **router, "excluded": excl,
            "stray_copper_removed": imported.get("stripped_new_items_on_forbidden_nets", 0),
            "stray_copper_nets": imported.get("stripped_nets", []),
            # footprints the SES placement had moved, put back (kicad_ops import-ses)
            **{k: imported.get(k) for k in ("footprints_restored", "footprint_max_shift_mm",
                                            "footprint_max_rotation_deg", "footprints_flipped_back")}}


def _timespan(seconds: int) -> str:
    """HH:MM:SS, the form Freerouting parses for router.job_timeout."""
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _router_result(path: Path):
    """Freerouting's result manifest (None when it wrote none)."""
    try:
        return read_json(path)
    except ValueError as exc:  # e.g. cut short when kai's timeout killed the router
        return {"unreadable": f"{path.name}: {exc}"}


def _drc_inputs(run: Run, tree: Path) -> dict | None:
    """The DRC input manifest of a candidate's project copy; None when an input cannot be read."""
    try:
        return manifest(run, "drc", tree)
    except (OSError, ValueError):
        return None


def evaluate_candidate(run: Run, cand_dir: Path, pcb: Path, pro: Path, base_facts: dict,
                       protected: set, ripped: set, source_revision=None) -> dict:
    inputs = _drc_inputs(run, cand_dir / "project")
    facts = board_facts(pcb, fresh_output(cand_dir / "facts.json", run.path))
    drc = run_drc(pcb, cand_dir, "candidate")
    metrics = compute_metrics(facts, pro)
    write_json(cand_dir / "metrics.json", metrics)
    integ = integrity(base_facts, facts, protected, ripped)
    from . import route_source
    if source_revision:
        route_source.check(run, source_revision)
        route_source.check_project(run, cand_dir / "project", source_revision, routed=True)
        _, selected, _ = route_source.select(run, source_revision["selector"])
        baseline_pro = selected.with_suffix(".kicad_pro")
    else:
        baseline_pro = run.project_files("work")["pro"]
    if sha256_file(pro) != sha256_file(baseline_pro):
        # Router integrity uses the selected project; adoption separately compares the derived edit to work.
        integ["issues"].append({"type": "project_rules_changed", "file": str(pro)})
        integ["ok"] = False
    result = {
        "drc": {k: drc[k] for k in ("by_severity", "by_type", "unconnected_count", "parity_count")},
        "totals": metrics["totals"], "netclass_width_violations": len(metrics["netclass_width_violations"]),
        "width_semantics": metrics.get("width_semantics"),
        "preferred_width_deviations": len(metrics.get("preferred_width_deviations", [])),
        "integrity": integ,
        # what the numbers above describe (_result_state); None: an input was unreadable or changed meanwhile
        "inputs_sha256": digest(inputs) if inputs and _drc_inputs(run, cand_dir / "project") == inputs else None,
    }
    if source_revision:
        from .pcb_route_checks import route_checks
        checks = route_checks(run, cand_dir / "route-checks", cand_pcb=pcb, source_revision=source_revision)
        result["route_checks"] = checks
        for reason in checks["blocking"] + checks["findings"]:
            integ["issues"].append({"type": "routing_policy", "reason": reason})
        if checks["blocking"] or checks["findings"]:
            integ["ok"] = False
    return result


def _protected(run: Run, base_facts: dict, ripup: set, exclude: set) -> set:
    """Nets a candidate must leave exactly unchanged. Partial re-route: all but the targets; bulk route: the
    critical (excluded) nets."""
    return (set(base_facts["nets"]) - ripup) if ripup else (exclude & critical_set(run))


def _route_grid(run: Run, plan, cand_dir: Path, out_pcb: Path, work: Path, a) -> dict:
    """The grid engine (kailib.pcb_route) on a prepared plan; the resolved job file stays with the candidate."""
    from . import pcb_route
    write_json(cand_dir / "route-jobs.json", plan.resolved)
    return pcb_route.route_candidate(run, plan, out_pcb, work, timeout=a.timeout)


def make_candidate(run: Run, engine: str, label: str, ripup: set, exclude: set, a,
                   src_pcb: Path | None = None, notes: dict | None = None, fanout: bool | None = None,
                   grid=None, source_revision=None) -> dict:
    """grid: the pcb_route.prepare() plan of an --engine grid route (its job nets are `ripup`)."""
    from . import route_source
    from .pcb_contract import ContractError
    source_root, selected, revision = route_source.select(run, getattr(a, "board", "work"))
    if source_revision is not None and source_revision != revision:
        die("STALE selected project changed during routing preflight; refusing to refresh ancestry")
    if revision is not None and src_pcb is not None and src_pcb != selected:
        die("edit-derived routing cannot replace the selected source PCB")
    src_pcb = src_pcb or selected
    if grid is not None and revision is not None and grid.source_revision != revision:
        die("STALE grid plan: selected project revision changed before candidate creation")
    cid = _next_candidate_id(run, engine, label)
    cand_dir = run.path / "candidates" / cid
    work = cand_dir / "_route"
    cand_dir.mkdir(parents=True)  # a new folder: refused if the id is taken
    work.mkdir()
    record = {"id": cid, "dir": str(cand_dir), "engine": engine, "label": label, "created": now(),
              "source_pcb": str(src_pcb), "ripup_nets": sorted(ripup), "excluded_nets": sorted(exclude),
              "gate": run.meta.get("gate", {}).get("status"),
              **(notes or {})}
    if revision:
        record["source_revision"] = revision
    try:
        mirror = (route_source.mirror(run, source_root, cand_dir / "project") if revision
                  else _mirror_project(run, cand_dir / "project"))
        record["pcb"] = str(mirror["pcb"])
        route_source.check(run, revision)
        if revision:
            route_source.check_project(run, cand_dir / "project", revision)
        # Both engines execute on private copies. Project sidecars remain adjacent to the PCB.
        routed_source = mirror["pcb"] if revision else src_pcb
        record["source_pcb_sha256"] = sha256_file(routed_source)
        base_facts = board_facts(routed_source, fresh_output(work / "base-facts.json", run.path))
        if engine == "freerouting":
            res = _route_freerouting(run, routed_source, mirror["pcb"], work, ripup, exclude, a, fanout)
        elif engine == "grid" and grid is not None:
            res = _route_grid(run, grid, cand_dir, mirror["pcb"], work, a)
        else:
            die(f"unknown engine {engine}")
        record["route"] = res
        route_source.check(run, revision)
        if res.get("ok"):
            if revision:
                # Policy checks discover a grid job file through this new candidate's engine record.
                write_json(cand_dir / "candidate.json", record)
            record["evaluation"] = evaluate_candidate(
                run, cand_dir, mirror["pcb"], mirror["pro"], base_facts,
                _protected(run, base_facts, ripup, exclude), ripup,
                **({"source_revision": revision} if revision else {}))
            route_source.check(run, revision)
            if revision:
                if record["evaluation"].get("integrity", {}).get("ok"):
                    route_source.derive(run, cand_dir, record, revision)
                else:
                    record["route"] = {**record["route"], "ok": False,
                                       "error": "selected-source router integrity failed; no derived edit created"}
                    record["derived_edit_status"] = "refused"
        route_source.check(run, revision)
    except BaseException as exc:
        record["route"] = {"ok": False, "error": str(exc) or type(exc).__name__}
        if record.get("derived_edit_status") == "checking":
            record["derived_edit_status"] = "failed"
        write_json(cand_dir / "candidate.json", record)
        if isinstance(exc, ContractError):
            die(f"routing source refused at {exc.path}: {exc.reason} (failed diagnostics: {cand_dir})")
        raise
    write_json(cand_dir / "candidate.json", record)
    run.journal("candidate", id=cid, engine=engine, ok=record["route"].get("ok"), label=label,
                **({"derived_edit": record["derived_edit"]} if record.get("derived_edit") else {}))
    return record


def _cmd_route_grid(run: Run, a, revision=None) -> int:
    """kai route --engine grid --jobs FILE | --connect A B | --intent FILE: refusals before routing, then candidate."""
    from . import pcb_route, pcb_route_intent, pcb_io, route_source
    from .core import NativeKernelError
    from .pcb_contract import ContractError
    from .pcb_geodesic import BackendError
    from .pcb_route_native import check_grid_effort
    connects = getattr(a, "connect", None) or []
    intent_arg = getattr(a, "intent", None)
    raw_effort = getattr(a, "grid_effort", None)
    grid_effort = 1 if raw_effort is None else raw_effort
    intent_opts = {
        "margin": getattr(a, "margin", None),
        "pitch": getattr(a, "pitch", None),
        "layers": getattr(a, "layers", None),
        "via_max": getattr(a, "via", None),
        "width": getattr(a, "width", None),
    }
    sources_given = int(bool(a.jobs)) + int(bool(connects)) + int(bool(intent_arg))
    if sources_given != 1:
        die("--engine grid needs exactly one of --jobs FILE, --connect START GOAL, or --intent FILE")
    if a.jobs and any(v is not None for v in intent_opts.values()):
        die("--margin, --pitch, --layers, --via and --width belong to --connect / --intent (not --jobs)")
    if a.nets or a.exclude or a.angle or getattr(a, "no_fanout", False):
        die("--engine grid takes its nets from --jobs/--connect/--intent and its style from the run's profile; "
            "--nets, --exclude, --angle and --no-fanout belong to --engine freerouting")
    if not (run.path / "critical-nets.json").exists():
        die("run `kai classify <run>` and review critical-nets.json before routing")
    selector = getattr(a, "board", "work")
    compiled_from = None
    try:
        grid_effort = check_grid_effort(grid_effort)
        if a.jobs:
            jobs_path = pcb_io.resolve_json_input(run, a.jobs, field="/jobs")
            doc = pcb_route.load_jobs(jobs_path)
            source_label = str(a.jobs)
        else:
            intent_path = pcb_io.resolve_json_input(run, intent_arg, field="/intent") if intent_arg else None
            compiled_from = "intent" if intent_path else "connect"
            jobs_path, doc = pcb_route_intent.compile_intent(
                run,
                selector=selector,
                connects=[tuple(pair) for pair in connects] if connects else None,
                intent_path=intent_path,
                timeout=a.timeout,
                grid_effort=grid_effort,
                **intent_opts,
            )
            source_label = str(jobs_path)
        _, selected, _ = route_source.select(run, selector)
    except ContractError as exc:
        die(f"grid routing input refused at {exc.path or '/'}: {exc.reason}")
    nets = {job["net"] for job in doc["jobs"]}
    crit = critical_set(run)
    if nets & crit and not a.allow_critical:
        die(f"refusing to auto-route critical nets {sorted(nets & crit)} (use --allow-critical with a reviewed reason)")
    if not a.allow_offboard:
        facts = board_facts(selected, fresh_output(run.reports / "facts-route-source.json", run.path))
        offboard = {p["net"] for fp in facts["footprints"] for p in fp["pads"]
                    if p["net"] and p.get("inside_outline") is False}
        if offboard & nets:
            die(f"nets touch pads outside the board outline (fix placement first): {sorted(offboard & nets)}")
    try:
        plan = pcb_route.prepare(run, doc, timeout=a.timeout, selector=selector, grid_effort=grid_effort)
    except ContractError as exc:
        die(f"job file {source_label} refused at {exc.path or '/'}: {exc.reason}")
    except (NativeKernelError, BackendError) as exc:
        die(f"--engine grid: {exc}")
    notes = {"jobs_file": str(jobs_path), "jobs_sha256": sha256_file(jobs_path)}
    if compiled_from:
        notes["compiled_from"] = compiled_from
    if nets & crit:
        notes["critical_nets_routed"] = sorted(nets & crit)
    rec = make_candidate(run, "grid", a.label, nets, set(), a, notes=notes, grid=plan,
                         **({"source_revision": revision} if revision else {}))
    print_json(rec)
    return 0 if rec["route"].get("ok") else 1


def _net_set(value) -> set:
    if not value:
        return set()
    if isinstance(value, str):
        return set(filter(None, value.split(",")))
    return {str(item) for item in value if item}


def cmd_route(a) -> int:
    run = Run.resolve(a.run)
    from . import route_source
    from .pcb_contract import ContractError
    try:
        _, selected, revision = route_source.select(run, getattr(a, "board", "work"))
    except ContractError as exc:
        die(f"routing source refused at {exc.path}: {exc.reason}")
    if banner := run.gate_banner():
        print(f"[kai] {banner}", file=sys.stderr)
    if a.engine == "grid":
        return _cmd_route_grid(run, a, revision=revision)
    if (any(getattr(a, name, None) for name in ("jobs", "connect", "intent", "margin", "pitch", "layers", "width"))
            or getattr(a, "via", None) is not None
            or getattr(a, "grid_effort", None) is not None):
        die("--jobs, --connect, --intent, --grid-effort and local grid options belong to --engine grid")
    ripup = _net_set(a.nets)
    exclude = _net_set(a.exclude)
    if not (run.path / "critical-nets.json").exists():
        die("run `kai classify <run>` and review critical-nets.json before routing")
    crit = critical_set(run)
    if ripup & crit and not a.allow_critical:
        die(f"refusing to auto-route critical nets {sorted(ripup & crit)} (use --allow-critical with a reviewed reason)")
    if not ripup and not a.allow_critical:
        exclude |= crit
    facts = board_facts(selected, fresh_output(run.reports / "facts-route-source.json", run.path))
    if not a.allow_offboard:
        # Nets that reach a pad outside Edge.Cuts are blocked by placement, not by
        # routing: routing them can only create edge-clearance violations.
        offboard = {p["net"] for fp in facts["footprints"] for p in fp["pads"]
                    if p["net"] and p.get("inside_outline") is False}
        if offboard & ripup:
            die(f"nets touch pads outside the board outline (fix placement first): {sorted(offboard & ripup)}")
        if offboard - exclude:
            print(f"[kai] excluding {len(offboard - exclude)} net(s) with pads outside the board outline "
                  f"(placement blocker): {sorted(offboard - exclude)}", file=sys.stderr)
        exclude |= offboard
    # KiCad's DSN export turns every arc into a straight chord, so the router sees copper that is not
    # there and a re-routed net loses its arcs: nets with arcs are routed only when named explicitly.
    arcs, notes = arc_nets(facts), {}
    if ripup:
        # Partial re-route: every net except the targets stays exactly as it is.
        exclude = set()
        if ripup & arcs:
            notes["arc_nets_replaced"] = sorted(ripup & arcs)
            print(f"[kai] WARNING: named net(s) with arcs (drawn arcs or fillets) are re-routed with straight "
                  f"segments; their arcs will be replaced: {notes['arc_nets_replaced']}", file=sys.stderr)
    elif arcs - exclude:
        notes["arc_nets_excluded"] = sorted(arcs - exclude)
        print(f"[kai] excluding {len(arcs - exclude)} net(s) with arcs (the DSN export would turn them into "
              f"chords; name a net with --nets to re-route it anyway): {notes['arc_nets_excluded']}",
              file=sys.stderr)
        exclude |= arcs
    rec = make_candidate(run, a.engine, a.label, ripup, exclude, a, notes=notes,
                         **({"fanout": False} if getattr(a, "no_fanout", False) else {}),
                         **({"source_revision": revision} if revision else {}))
    print_json(rec)
    return 0 if rec["route"].get("ok") else 1


def _load_candidates(run: Run, ids: list) -> list:
    cdir = run.path / "candidates"
    if not ids:
        ids = sorted(d.name for d in cdir.iterdir()) if cdir.exists() else []
    out = []
    for cid in ids:
        matches = [d for d in cdir.iterdir() if d.name == cid or d.name.startswith(cid)]
        if matches:
            rec = read_json(matches[0] / "candidate.json")
            if rec and rec.get("id") != matches[0].name:
                die(f"{matches[0] / 'candidate.json'} names candidate {rec.get('id')!r}, not its own folder")
            out.append(rec)
    return [c for c in out if c]


def baseline_dir(run: Run, target: str = "work") -> Path:
    """The baseline's own facts-<target>.json and drc-<target>.json: never reports/facts-* or reports/drc-*, which
    `kai facts`, `kai drc` and `kai final` write for the board of that moment."""
    return run.reports / f"baseline-{target}"


def _baseline_files(run: Run, target: str) -> dict:
    """{name: SHA-256, None when missing or reached through a link} of the baseline's evidence files."""
    folder = baseline_dir(run, target)
    return {name: sha256_file(folder / name)
            if inside_unlinked(folder / name, run.path) and (folder / name).is_file() else None
            for name in (f"facts-{target}.json", f"drc-{target}.json", f"drc-{target}.raw.json")}


def _baseline_key(inputs: dict, target: str) -> str:
    return check_key(inputs, f"baseline:v2:{target}:facts{FACTS_SCHEMA}")


def baseline_record(run: Run, target: str = "work") -> dict:
    """The stored evaluation of the board of `target`, made again when a DRC input or one of its own evidence
    files (baseline_dir) changed: callers read those files after a hit."""
    pf = run.project_files(target)
    path = run.reports / f"baseline-{target}.json"
    # Everything DRC reads, or a rules-only or subsheet-only change (kai edit --apply) would leave a stale
    # baseline for the acceptance gate.
    inputs = run_manifest(run, "drc", target)
    key = _baseline_key(inputs, target)
    hit = read_record(path)
    if (isinstance(hit, dict) and hit.get("key") == key and None not in (hit.get("files") or {None: None}).values()
            and hit["files"] == _baseline_files(run, target)):
        return hit
    out = baseline_dir(run, target)
    facts = board_facts(pf["pcb"], fresh_output(out / f"facts-{target}.json", run.path))
    drc = run_drc(pf["pcb"], out, target)
    metrics = compute_metrics(facts, pf["pro"])
    label = "work(current)" if target == "work" else "original(user)"
    rec = {"id": label, "engine": "-", "key": key, "files": _baseline_files(run, target), "route": {"ok": True, "seconds": 0},
           "evaluation": {"drc": {k: drc[k] for k in ("by_severity", "by_type", "unconnected_count", "parity_count")},
                          "totals": metrics["totals"],
                          "netclass_width_violations": len(metrics["netclass_width_violations"]),
                          "width_semantics": metrics.get("width_semantics"),
                          "preferred_width_deviations": len(metrics.get("preferred_width_deviations", [])),
                          "integrity": {"ok": True, "issues": []}}}
    if not inputs_unchanged(run, inputs, target):
        rec["key"] = None  # judged once, never reused
    write_json(path, rec)
    return rec


def baseline_drc(run: Run, rec: dict, target: str = "work") -> dict | None:
    """The raw DRC report behind `rec`, a baseline_record of `target`, as complete evidence; None unless the DRC
    inputs are all readable and still those it was made from, and its files are those it recorded."""
    inputs = run_manifest(run, "drc", target)
    if inputs["unbound"] or rec.get("key") is None or rec["key"] != _baseline_key(inputs, target):
        return None
    if rec["files"] != _baseline_files(run, target):
        return None
    return completed_drc_report(baseline_dir(run, target) / f"drc-{target}.raw.json", 0)


def _row(c: dict, extra: dict) -> dict:
    ev = c.get("evaluation") or {}
    d, t = ev.get("drc", {}), ev.get("totals", {})
    return {"id": c["id"], "engine": c["engine"], "ok": c["route"].get("ok"),
            "unconnected": d.get("unconnected_count"), "drc_errors": d.get("by_severity", {}).get("error"),
            "drc_warnings": d.get("by_severity", {}).get("warning"), "parity": d.get("parity_count"),
            "length_mm": t.get("track_length"), "vias": t.get("vias"), "segments": t.get("segments"),
            "mean_detour": t.get("mean_detour"), "max_detour": t.get("max_detour"),
            "width_violations": ev.get("netclass_width_violations"),
            "width_semantics": ev.get("width_semantics", "legacy-netclass-floor"),
            "preferred_width_deviations": ev.get("preferred_width_deviations"),
            "integrity": (ev.get("integrity") or {}).get("ok"), "seconds": c["route"].get("seconds"), **extra}


# Ground nets for the gnd_unconnected reference count of `kai compare` (net names).
GROUND_NET_RE = re.compile(r"GND|VSS|GROUND", re.I)


def _compare_extra(facts_path: Path, pcb: Path, drc_path: Path, style: dict | None) -> dict:
    """gnd_unconnected from a stored DRC summary (run_drc) and style violations from stored facts (made again from
    `pcb` when an older kicad_ops wrote them: load_facts); None where the file is missing (a candidate whose
    routing failed) or the run profile defines no style."""
    drc, facts = read_json(drc_path), None
    if style and facts_path.exists():
        facts = load_facts(facts_path, pcb) if pcb.is_file() else read_json(facts_path)
    found = style_check(style, facts) if facts else None
    return {"gnd_unconnected": None if drc is None else
            sum(n for net, n in drc["unconnected_by_net"].items() if GROUND_NET_RE.search(net)),
            "style_violations": None if found is None else len(found["violations"]),
            "style_by_kind": None if found is None else found["by_kind"]}


def _result_state(run: Run, cand: dict, pcb: Path, work: dict) -> tuple[str | None, list[str]]:
    """(state, reasons) of a stored candidate evaluation against `work`, the DRC manifest of work/ now.

    current: it describes the candidate's copy, whose inputs and source board are those of work now;
    historical: the copy differs from work now, or was routed from another board, so the row and the work row are
    not measured alike; stale: the copy changed after the evaluation; unknown: kai cannot tell. None: no evaluation.
    """
    evaluation = cand.get("evaluation")
    if not evaluation:
        return None, []
    tree = run.path / "candidates" / cand["id"] / "project"
    if not pcb.is_file() or not inside_unlinked(pcb, run.path):
        return "unknown", ["its project copy is missing or reached through a link"]
    own = _drc_inputs(run, tree)
    if own is None:
        return "unknown", ["an input of its project copy cannot be read"]
    recorded, source = evaluation.get("inputs_sha256"), cand.get("source_pcb_sha256")
    if recorded and recorded != digest(own):
        return "stale", ["its project copy, a library it reads or KiCad changed after the evaluation"]
    board = pcb.relative_to(tree).as_posix()
    reasons = [f"{d['class']} {d['input']} differs from work now" for d in differences(work, own)
               if d["input"] != board]
    if source and source != work["files"][board]:
        reasons.append("routed from another board than work has now")
    if reasons:
        return "historical", reasons
    if not recorded or not source:
        return "unknown", ["its inputs or source board were not recorded"]
    if not same_inputs(*({**m, "files": {k: v for k, v in m["files"].items() if k != board}} for m in (work, own))):
        return "unknown", ["kai cannot read every input: " + ", ".join(e["input"] for e in own["unbound"])]
    return "current", []


def cmd_compare(a) -> int:
    run = Run.resolve(a.run)
    if getattr(a, "explain", False):
        from .comparison import explain
        return explain(run, a)
    if any(getattr(a, opt, None) for opt in ("edit", "pads", "objective", "no_overlay")):
        die("--edit, --pads, --objective and --no-overlay require --explain")
    style = run_style(run)
    rows = []
    for target in ("original", "work"):
        rec = baseline_record(run, target)
        rows.append(_row(rec, _compare_extra(baseline_dir(run, target) / f"facts-{target}.json",
                                             run.project_files(target)["pcb"],
                                             baseline_dir(run, target) / f"drc-{target}.json", style)))
        state = ("current", []) if rec.get("key") else ("unknown", ["its inputs changed while it was measured"])
        rows[-1].update(zip(("result_state", "result_reasons"), state))
    work = run_manifest(run, "drc")
    for c in _load_candidates(run, a.candidates):
        cand_dir = run.path / "candidates" / c["id"]  # _load_candidates checked that the id names this folder
        pcb = cand_dir / "project" / run.meta["project_rel_dir"] / f"{run.meta['project_name']}.kicad_pcb"
        rows.append(_row(c, _compare_extra(cand_dir / "facts.json", pcb, cand_dir / "drc-candidate.json", style)))
        rows[-1].update(zip(("result_state", "result_reasons"), _result_state(run, c, pcb, work)))
    write_json(run.reports / "comparison.json", rows)
    give_result({"report": str(run.reports / "comparison.json"), "rows": rows})
    cols = ["id", "ok", "result_state", "unconnected", "gnd_unconnected", "drc_errors", "drc_warnings", "parity",
            "length_mm", "vias", "segments", "mean_detour", "max_detour", "preferred_width_deviations", "style_violations",
            "integrity", "seconds"]
    print(" | ".join(cols))
    for r in rows:
        print(" | ".join(str(r.get(c)) for c in cols))
    for r in rows:
        if r["result_reasons"]:
            print(f"{r['id']}: {r['result_state']} result: {'; '.join(r['result_reasons'])}")
    print(f"gnd_unconnected: unconnected items on ground nets (names matching {GROUND_NET_RE.pattern}, "
          "case-insensitive); a reference count, not a quality verdict on its own")
    print(f"style_violations: tracks the run profile's style does not allow ({describe_style(style)})"
          if style else "style_violations: None (the run profile defines no routing style)")
    return 0


# --------------------------------------------------------------------------
# inefficiency scan, optimisation with automatic rollback
# --------------------------------------------------------------------------

def cmd_inefficiency(a) -> int:
    run = Run.resolve(a.run)
    if a.candidate:
        cand_dir, pcb = candidate_paths(run, _load_candidates(run, [a.candidate])[0])
        facts, metrics = load_facts(cand_dir / "facts.json", pcb), read_json(cand_dir / "metrics.json")
    else:
        baseline_record(run)
        facts = load_facts(baseline_dir(run) / "facts-work.json", run.project_files("work")["pcb"])
        metrics = compute_metrics(facts, run.project_files()["pro"])
    crit = critical_set(run)
    # Nets with arcs are judged too (every arc is a jog) but listed apart, not proposed: re-routing them replaces
    # the arcs (DSN export makes chords).
    arcs = arc_nets(facts) - crit
    turns = jogs(facts)
    arc_count = Counter(t["net"] for t in facts["tracks"] if t.get("kind") == "arc")
    rows, arc_rows = [], []
    for net, r in metrics["per_net"].items():
        if net in crit or r["zone_net"] or r["length"] <= 0:
            continue
        reasons = []
        if r.get("detour", 0) >= a.detour:
            reasons.append(f"detour {r['detour']}x MST")
        conns = max(r["pads"] - 1, 1)
        if r["vias"] / conns > a.vias_per_connection:
            reasons.append(f"{r['vias']} vias for {conns} connections")
        if turns[net] / max(r["length"] / 10.0, 1) > a.segments_per_10mm:
            reasons.append(f"{turns[net]} jogs ({arc_count[net]} arcs) over {r['length']:.1f} mm")
        if len(r["layers"]) > 1 and r["pads"] == 2 and r["vias"] >= 2:
            reasons.append("2-pin net changes layer at least twice")
        if reasons:
            score = r.get("detour", 1.0) + r["vias"] * 0.5
            (arc_rows if net in arcs else rows).append(
                {"net": net, "score": round(score, 2), "reasons": reasons, "length": r["length"], "mst": r["mst"],
                 "vias": r["vias"], "segments": r["segments"], "jogs": turns[net], "arcs": arc_count[net]})
    rows.sort(key=lambda x: -x["score"])
    arc_rows.sort(key=lambda x: -x["score"])
    out = {"critical_nets_skipped": len(crit), "arc_nets_skipped": sorted(arcs), "arc_nets_flagged": arc_rows[: a.top],
           "candidates": rows[: a.top]}
    write_json(run.reports / "inefficiency.json", out)
    print_json(out)
    return 0
