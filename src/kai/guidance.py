"""A non-mutating view of run evidence. Suggestions carry no execution authority."""
from __future__ import annotations

from pathlib import Path

from . import check_inputs, core, export, library, lifecycle, project
from .board import DRC_FILES, UNCLASSIFIED, critical_classified
from .run import Run, read_journal


def cmd_history(run, limit):
    if not 1 <= limit <= 100:
        core.die("--history requires an integer from 1 to 100")
    keys = ("at", "event", "operation", "state", "result_sha256", "job_id", "ok", "verdict")
    events = [{k: event[k] for k in keys if k in event and isinstance(event[k], (str, bool))}
              for event in read_journal(run.path)[-limit:] if isinstance(event, dict)]
    core.print_json({"schema": "kai.history/1", "run_id": run.path.name, "events": events})
    return 0


def _stamp(run):
    """Catch changes to decision inputs while reading without taking the run lock."""
    paths = [run.meta_path, run.path / "journal.jsonl", run.path / "critical-nets.json",
             run.path / "candidates", run.path / "scratch/jobs", run.path / "review/plans",
             run.path / "analysis/deep_review.json", *sorted(run.reports.glob("*.json"))]
    return [(p.name, s.st_size, s.st_mtime_ns, s.st_ino) for p in paths if p.exists()
            for s in (p.stat(),)]


def _stop(run, reason, *, state="stable", **details):
    return {"schema": "kai.next/1", "run_id": run.path.name, "kind": run.kind,
            "consistency": state, "ready": [], "review_required": [], "approval_required": [],
            "blocked": [{"goal": "progress", "reason": reason, **details}],
            "hint": {"command": f"kai status {run.path.name} --next", "why": reason}}


def _interruption(run):
    lock = lifecycle.read_lock(run.path)
    if lock and not lifecycle.holds_lock(run.path) and (lock.get("live") or lock.get("note")):
        return _stop(run, "run_locked", state="busy")
    if run.meta.get("closing"):
        info = _stop(run, "close_interrupted")
        info["hint"] = lifecycle.next_step(run, [], {})
        info["approval_required"].append({"goal": "resume_close"})
        return info
    if (run.path / "scratch/jobs").is_dir():
        from .job_runtime import list_jobs
        jobs = list_jobs(run.path.name)["jobs"]
        recovery = [j["job_id"] for j in jobs if j["state"] == "recovery_required"]
        if recovery:
            return _stop(run, "recovery_required", jobs=recovery)
        active = [j["job_id"] for j in jobs if j["state"] in ("accepted", "running", "cancelling")
                  and j.get("operation") not in ("run.status", "run.start")]
        if active:
            return _stop(run, "job_in_progress", state="busy", jobs=active)
    return None


def _inputs(run):
    """What each check of work/ reads now (check_inputs), so a changed library makes its result stale too."""
    return {op: check_inputs.run_manifest(run, op) for op in check_inputs.OPERATIONS}


def _checks(run, work, focus, inputs=None):
    inputs = inputs or _inputs(run)
    checks = []
    for name, key, op, options in (
        ("erc-work", check_inputs.erc_key(inputs["erc"], "erc-work"), "check.erc", {}),
        ("erc-work-strict", check_inputs.erc_key(inputs["erc"], "erc-work-strict"), "check.erc", {"strict": True}),
        ("netlist-work", check_inputs.key(inputs["netlist"], "netlist:v4:work"), "check.netlist", {}),
    ):
        if not project.cache_valid(run, name, key):
            checks.append({"operation": op, "parameters": {"target": "work", "refresh": True, **options}})
    if work["pcb"]["sha256"]:
        drc = check_inputs.read_record(run.reports / "drc-work.inputs.json")
        if not check_inputs.binding_current(drc, inputs["drc"], run.reports, DRC_FILES):
            checks.append({"operation": "check.drc", "parameters": {"target": "work"}})
    if focus in ("placement", "routing"):
        checks.sort(key=lambda c: c["operation"] != "check.drc")
    return checks


def _library(run, result, final):
    digest = library.work_digest(run)
    check = core.read_json(run.reports / "libcheck.json") or {}
    result["hint"] = library.next_step(run, final)
    if not check or check.get("work_digest") != digest:
        result["ready"].append({"operation": "check.libcheck", "parameters": {}})
    elif not check.get("clean"):
        result["review_required"].append({"group": "library", "reason": "libcheck_findings"})
    elif final.get("work_digest") != digest:
        result["review_required"].append({"group": "library", "reason": "final_required"})
    elif final.get("verdict", {}).get("status") == "PASS":
        result["approval_required"].append({"goal": "close"})
    else:
        result["blocked"].append({"goal": "close_done", "reason": "final_not_passed"})
    return digest


def _review_hint(run, result):
    r = run.path.name
    plan = result.get("review_plan")
    if plan:
        state = plan["state"]
        if state == "ready" and not plan["reasons"]:
            return f"kai review-merge {r} --plan-id {plan['plan_id']}", "verify the assigned evidence"
        if state == "stale":
            from . import review_plan, review_reuse, schematic
            try:
                previous, _, _ = review_reuse.source(run, plan["plan_id"])
            except review_plan.ERRORS:
                return f"kai context {r}", "inspect prior scope and prepare a fresh review"
            if not schematic.happy_current(run, pcb=previous["pcb"]):
                return f"kai happy {r}", "refresh static analysis before reassessing review groups"
            return (f"kai review plan {r} --reuse-from {plan['plan_id']}",
                    "inspect prior scope and carry only groups with unchanged dependencies")
        if state != "merged":
            return f"kai context {r}", f"resolve {state} review items (see review_plan) before deciding the gate"
    else:
        from .schematic import happy_current
        if not happy_current(run):
            return f"kai happy {r}", "static analysis missing, incomplete or outdated"
        summary = core.read_json(run.reports / "deep-review-summary.json") or {}
        if (summary.get("source") != "kai review-merge" or summary.get("error")
                or summary.get("bound_inputs") != export.review_bound_inputs(run)):
            return (f"kai review plan {r}",
                    "define review scope once `kai datasheets` is done: PDFs added later make the plan stale")
    # A completed evidence packet is not a decision to pass it.
    result["review_required"].append({"group": "gate_decision", "reason": "independent_review",
                                       "evidence": "reports/deep-review-summary.json"})
    return f"kai context {r}", "review findings and unresolved requirements before choosing a gate status"


def _pending_candidates(run):
    """Only suggest finished board candidates from the current round of work."""
    from .routing import CANDIDATE_ID_RE
    if run.work_pcb_unjournaled():
        return []
    decided = {e.get("candidate") for k in ("accepted", "rejected") for e in run.meta.get(k, [])}
    pending = set()
    for entry in reversed(read_journal(run.path)):
        event = entry.get("event")
        if (event == "final" or event in export.WORK_CHANGING
                or (event == "cli" and entry.get("project_files_changed"))):
            break
        if event not in ("candidate", "refine"):
            continue
        cid = entry.get("id")
        if (not isinstance(cid, str) or cid in decided or not CANDIDATE_ID_RE.fullmatch(cid)
                or not cid[0].isdigit()):
            continue
        folder = run.path / "candidates" / cid
        path = folder / "candidate.json"
        board = folder / "project" / run.meta["project_rel_dir"] / f"{run.meta['project_name']}.kicad_pcb"
        if any(not core.inside_unlinked(p, run.path) or core.entry_problem(p) or not p.is_file()
               for p in (path, board)):
            continue
        record = core.read_json(path)
        if (record.get("id") == cid and (record.get("route") or {}).get("ok") is True
                and not record.get("source_revision") and not record.get("derived_edit")):
            pending.add(cid)
    return sorted(pending)


def _source_notice(run):
    """Why this run cannot publish as it is, and the way on; None when its source is as recorded."""
    from .source_apply import unexplained_changes
    try:
        source = project.verify_source(run, publish=False)
        entries = source.get("unapproved_source_changes") or []
        others = unexplained_changes(source)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        return f"the source could not be checked: {exc}"[:240]
    root = str(Path(str(run.meta.get("source_root"))))
    files = [e for e in entries if e.startswith(root)]
    if problem := source["source_root_problem"] or next((e for e in entries if e not in files), None):
        return f"the source could not be checked: {problem}"[:240]
    if not files:
        return None
    if run.kind == "project" and all(Path(e).suffix in (".kicad_pro", ".kicad_dru") for e in files):
        way = f"for a rule change by the user run `kai rules refresh {run.path.name}`"
    elif not others:
        way = "another run published them: a successor needs `kai start <source> --new --successor-of ... --reason ...`"
    else:
        way = "continue in a fresh run: `kai start <source> --new`"
    names = ", ".join(e[len(root):].lstrip("\\/") for e in files[:3]) + (", ..." if len(files) > 3 else "")
    return f"{len(files)} source file(s) changed since this run was copied, so it cannot publish ({names}); {way}"


def _notices(run):
    accepted = run.meta.get("accepted", [])
    applied = {str(e.get("candidate")).casefold() for e in accepted}
    since = str(accepted[-1].get("at") or "") if accepted else ""  # copies from before it are earlier attempts
    left = sorted(p.parent.name for p in run.path.glob("scratch/edit/*/kai-edit.json")
                  if f"manual:{p.parent.name}".casefold() not in applied
                  and str((check_inputs.read_record(p) or {}).get("prepared") or since) >= since)
    copies = f"edit copies not applied: {', '.join(left)} (reports/edit-<label>.json)" if left else None
    return [n for n in (_source_notice(run), copies) if n]


def _project(run, result, final, work, focus, inputs):
    r = run.path.name
    if work["outside_work"] or not work["pro"]["sha256"] or any(
            not s["sha256"] for s in work["schematic_sheets"]):
        return _stop(run, "missing_or_external_project_input")
    if bad := next((e["reason"] for e in inputs["erc"]["unbound"] if e["input"] == "project settings"), None):
        try:
            core.read_json(run.project_files("original")["pro"])
            repair = "repair it in work/"
        except (OSError, ValueError, RecursionError):
            repair = "original/ has it too, so repair the source project and start a new run"
        return _stop(run, "unreadable_evidence", state="unstable",
                     detail=f"{Path(work['pro']['path']).name}: {repair} ({bad})"[:240])
    gi = export.gate_integrity(run, current_work=work)
    result["gate"] = {"recorded": gi["recorded_status"], "effective": gi["status"],
                      "reasons": gi["reasons"]}
    release = export.release_status(run, work)
    if release["release_reasons"]:
        result["blocked"].append({"goal": "verified_release", "reason": "evidence_required",
                                  "evidence": release["release_reasons"]})
    checks = result["ready"] = _checks(run, work, focus, inputs)
    if unread := sorted({(e["input"], e["reason"]) for m in inputs.values() for e in m["unbound"]}):
        result["unbound_inputs"] = [{"input": i, "reason": r} for i, r in unread]
    if inputs["drc"]["kicad_cli"] is None:
        result["blocked"].append({"goal": "checks", "reason": "kicad_cli_not_found"})
    reviews = result["review_required"]
    if not gi["valid"]:
        reviews.append({"group": "schematic", "reason": gi["status"]})
    if "review_plan" in run.meta:
        from .review_plan import status
        plan = status(run)
        if plan:
            result["review_plan"] = plan
            if not plan["complete"]:
                reviews.append({"group": "review_plan", "reason": plan["state"]})
    if work["pcb"]["sha256"]:
        try:
            notice = None if critical_classified(run) else UNCLASSIFIED
        except (ValueError, AttributeError) as exc:
            notice = f"critical-nets.json cannot be read: {exc}"[:240]
        notices = [notice] if notice else []
        if (not (run.reports / "strict-drc-baseline.json").is_file()
                and check_inputs.same_inputs(inputs["drc"], check_inputs.run_manifest(run, "drc", "original"))):
            notices.append(f"no strict DRC baseline: run `kai drc {r} --strict` before the first change, it cannot be "
                           "made afterwards")
        if notices:
            result["notices"] = notices
    pending = _pending_candidates(run) if release["release_reasons"] and work["pcb"]["sha256"] else []
    if pending:
        reviews.append({"group": "candidates", "reason": "compare_required", "candidates": pending})
    if focus in ("placement", "routing") and not work["pcb"]["sha256"]:
        result["blocked"].append({"goal": focus, "reason": "missing_board"})

    if checks:
        first = checks[0]
        cmd = first["operation"].split(".")[1]
        flags = " --strict" if first["parameters"].get("strict") else ""
        if first["parameters"].get("refresh"):
            flags += " --force"
        hint = f"kai {cmd} {r}{flags}", "check missing or stale for the current inputs"
    elif not gi["valid"] or result.get("review_plan", {}).get("complete") is False:
        hint = _review_hint(run, result)
    elif pending:
        hint = f"kai compare {r} {' '.join(pending)} --explain", (
            "compare candidates against current work; if none is adopted, go on with `kai final`")
    elif release["release_reasons"]:
        hint = f"kai final {r}", "inspect the latest verification and its blockers"
        if (final.get("verdict", {}).get("status") == "FAIL"
                and not any("run kai final again" in x for x in release["release_reasons"])):
            reviews.append({"group": "final", "reason": "failed_verification"})
            hint = f"kai report {r}", "review failures before another final check"
    else:
        result["approval_required"].append({"goal": "close", "evidence": "reports/final.json"})
        hint = f"kai report {r}", "review the report before deciding whether to close"
    result["hint"] = dict(zip(("command", "why"), hint))
    return result


def observe(run: Run, focus=None) -> dict:
    """Inspect only. Do not start tools or retry if a writer races this observation."""
    try:
        stop = _interruption(run)
        if stop:
            return stop
        before = _stamp(run)
        if core.read_json(run.meta_path) != run.meta:
            return _stop(run, "inputs_changed", state="unstable")
        final = core.read_json(run.reports / "final.json") or {}
        result = {"schema": "kai.next/1", "run_id": run.path.name, "kind": run.kind,
                  "consistency": "stable", "ready": [], "blocked": [], "review_required": [],
                  "approval_required": []}
        if run.kind == "library":
            original = _library(run, result, final)
            current = library.work_digest(run)
        else:
            original = export.work_files(run), _inputs(run)
            result = _project(run, result, final, original[0], focus, original[1])
            current = export.work_files(run), _inputs(run)
        if notices := result.pop("notices", []) + _notices(run):
            result["notices"] = notices
        if current != original or before != _stamp(run):
            return _stop(run, "inputs_changed", state="unstable")
        return _interruption(run) or result
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        return _stop(run, "unreadable_evidence", state="unstable", detail=str(exc)[:240])


def cmd_next(run, focus):
    if focus and (focus == "library") != (run.kind == "library"):
        core.die("--focus must match the run kind")
    core.print_json(observe(run, focus))
    return 0
