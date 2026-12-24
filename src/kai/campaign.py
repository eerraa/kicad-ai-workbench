"""Where several runs of one change stand (libraries plus the boards that use them), and the next command of each.

Read-only: kai.campaign/1 is a file the caller owns, every state is derived again from the runs on each read, and
nothing here submits, publishes, approves, gates, adopts or closes. A unit is one run:

  {"schema": "kai.campaign/1", "purpose": TEXT, "units": [
     {"id": ID, "run": RUN | "start": <kai.job-request/1 run.start with new: true>,
      "publish": [work-relative file, ...], "needs": [unit id, ...]}]}

`publish` names the files the unit is to write to the source (none: it only has to pass final). `needs` names units
that must be complete before this one is started or published, so the file states the order of library and boards.

States: completed; completed_then_superseded (its own final and publications hold, and every later source change is
the validated publication of another unit); successor_required (a recorded publication overtook an unfinished unit, or
came from outside the campaign); approval_required; in_progress; final_failed; waiting; start_required; starting;
closed; and, to be inspected first, conflict, interrupted and unavailable (also when the run that published a later
change is closed: its archived record is not validated). Only the first two count as complete.
"""
from __future__ import annotations

from pathlib import Path

from jsonschema import Draft202012Validator

from . import check_inputs, core, export, guidance, impact, job_runtime, lifecycle, project, source_apply
from .job_schema import IDENTIFIER, TERMINAL, TEXT, obj, plain_id, relative_path, validate_request
from .run import read_journal

SCHEMA = "kai.campaign/1"
STATUS_SCHEMA = "kai.campaign-status/1"
COMPLETE = ("completed", "completed_then_superseded")
_UNIT = {**obj({"id": IDENTIFIER, "run": IDENTIFIER, "start": {"type": "object"},
                "publish": {"type": "array", "items": TEXT, "uniqueItems": True},
                "needs": {"type": "array", "items": IDENTIFIER, "uniqueItems": True}}, ["id"]),
         "oneOf": [{"required": ["run"]}, {"required": ["start"]}]}
SPEC = obj({"schema": {"const": SCHEMA}, "purpose": TEXT,
            "units": {"type": "array", "items": _UNIT, "minItems": 1, "maxItems": 100}}, ["schema", "purpose", "units"])


def validate(spec) -> dict:
    """The spec with each unit's `run` filled in; a start request fixes it in advance as start-<request_id>."""
    if error := next(Draft202012Validator(SPEC).iter_errors(spec), None):
        raise ValueError(f"invalid campaign: {error.json_path}: {error.message[:500]}")
    units = []
    for unit in spec["units"]:
        unit = {"publish": [], "needs": [], **unit}
        unit["publish"] = [relative_path(rel).as_posix() for rel in unit["publish"]]
        if "start" in unit:
            start = unit["start"] = validate_request(unit["start"])
            if start["operation"] != "run.start" or start["parameters"].get("new") is not True:
                raise ValueError(f"unit {unit['id']}: start must be a run.start request with new: true, which alone "
                                 "fixes the run it creates")
            unit["run"] = f"start-{start['request_id']}"
        plain_id(unit["run"])
        units.append(unit)
    for key in ("id", "run"):
        values = [u[key].casefold() for u in units]
        if len(set(values)) != len(values):
            raise ValueError(f"two units have the same {key}")
    open_, done = {u["id"]: set(u["needs"]) for u in units}, set()
    if unknown := set().union(*open_.values()) - set(open_):
        raise ValueError(f"needs names no unit: {', '.join(sorted(unknown))}")
    while ready := {i for i, needs in open_.items() if needs <= done}:
        done |= ready
        open_ = {i: needs for i, needs in open_.items() if i not in ready}
    if open_:
        raise ValueError(f"needs form a cycle: {', '.join(sorted(open_))}")
    return {**spec, "units": units}


def _start(unit: dict) -> tuple[str, str] | None:
    """(state, reason) while the unit's start request has not produced its run; None once it has."""
    job_id = unit["start"]["request_id"]
    directory = job_runtime._find_start_job(job_id)
    if directory is None:
        return "start_required", "its start request has not been submitted"
    run = directory.parents[2].name
    if run != unit["run"] or job_runtime._read(directory, "request.json") != unit["start"]:
        return "conflict", f"request {job_id} was used for run {run} or with other parameters"
    state = job_runtime.status(run, job_id)
    if state["state"] == "completed":
        return None
    if state["state"] in TERMINAL or state["state"] == "recovery_required":
        return "unavailable", f"start job {state['state']}: {state.get('error')}; a new attempt needs a new request_id"
    return "starting", f"start job {state['state']}"


def _publications(run, files: list[str], source: dict, records: dict, closed: dict) -> list[dict]:
    """Each file to publish against this run's validated records and the bytes the source holds now."""
    out = []
    explained = {e["path"]: e for e in source.get("explained_external_applies", [])}
    for rel in files:
        path = Path(run.meta["source_root"]) / rel
        now, work = source_apply._hash(path), source_apply._hash(run.tree() / rel)
        last = max((r for r in records.get(rel, []) if r["native"]), key=lambda r: r["order"], default=None)
        later = explained.get(str(path))
        gone = closed.get(str(path))
        if last and not later and not gone and last["sha256"] != now:  # changed by its owner: never offered again
            row = {"state": "conflict", "record": last["record"]}
        elif last and last["sha256"] == work:
            row = {"state": "published", "record": last["record"], "sha256": work}
            if later:
                row.update(state="superseded", by=later["run"])
            elif gone:
                row.update(state="superseded_unverified", by=gone)
        elif work is None:
            row = {"state": "missing_in_work"}
        else:
            row = {"state": "unchanged" if work == now else "pending"}
        out.append({"file": rel, **row})
    return out


_NOT_VERIFIED = "final has not verified the publication"
_LIBRARY_CHANGED = "a library outside the run changed"


def _final(run, publications: list[dict]) -> tuple[str, list[str]]:
    """(PASS, FAIL, stale or missing, why it is stale): whether final.json still describes this run. Earlier check
    receipts are not judged: final repeats those checks and rewrites their reports."""
    final = core.read_json(run.reports / "final.json") or {}
    verdict = (final.get("verdict") or {}).get("status")
    if verdict not in ("PASS", "FAIL"):
        return "missing", ["no final verdict"]
    events, why = read_journal(run.path), []
    last = max((i for i, e in enumerate(events) if e.get("event") == "final"), default=None)
    if last is None or events[last].get("verdict") != verdict:
        why.append("the journal does not record this final")
    elif later := [e["event"] for e in events[last + 1:] if export._invalidates(e)]:
        why.append(f"changed after final: {', '.join(later)}")
    checked = final.get("source_apply_work_files")
    if (not isinstance(checked, dict) or final.get("source_apply_work_stable") is not True
            or not source_apply.work_stable(checked, source_apply.work_snapshot(run))):
        why.append("work/ differs from what final checked")
    root = Path(run.meta["source_root"])
    seen = {(Path(r["path"]), r["sha256"]) for r in final.get("approved_source_applies") or []}
    if any((root / p["file"], p["sha256"]) not in seen for p in publications if "sha256" in p):
        why.append(_NOT_VERIFIED)
    if run.kind == "project":
        if export.gate_integrity(run)["invalidated"]:
            why.append("the schematic gate is invalidated")
        if run.work_pcb_unjournaled():
            why.append("the work PCB changed outside kai")
        before = final.get("external_libraries")  # a final of an older kai did not record them (as in kai export)
        if isinstance(before, dict) and before != check_inputs.external_libraries(run):
            why.append(_LIBRARY_CHANGED)
    return ("stale", why) if why else (verdict, [])


def _assess(unit: dict, runs: set, waiting: list[str]) -> dict:
    """State, evidence and next command of a unit whose run exists."""
    name = unit["run"]

    def out(state, reasons, command=None, **more):
        return {"state": state, "reasons": reasons, "next": command and {"command": command}, **more}

    try:
        run = impact.open_run(lifecycle.RUNS / name)
    except ValueError as exc:
        return out("unavailable", [str(exc)], f"kai status {name} --next")
    observed = guidance.observe(run)
    stop = [b["reason"] for b in observed["blocked"] if b["goal"] == "progress"]
    if stop or observed["consistency"] != "stable":
        return out("unavailable", stop or [observed["consistency"]], f"kai status {name} --next")

    source = project.verify_source(run, publish=False)
    records, rejected = source_apply._approved_records_meta(run)
    interrupted = [r["record"] for r in rejected if source_apply.reached_source(Path(r["record"]))
                   and not source_apply.ended_untouched(run, Path(r["record"]), records)]
    closed = {e["path"]: e["run"] for e in source.get("archived_unverified_applies", [])}
    publications = _publications(run, unit["publish"], source, records, closed)
    final, why = _final(run, publications)
    states = {p["state"] for p in publications}
    evidence = {"publish": publications, "final": final}
    if run.kind == "project":  # final reports the gate but does not require it: neither does a complete unit
        evidence["gate"] = export.gate_integrity(run)["status"]
    if interrupted:
        return out("interrupted", ["inspect the publication record, files and backups"
                                   f"{'' if source_apply.final_since(run, Path(r)) else ', then run kai final'}: {r}"
                                   for r in interrupted],
                   **evidence)
    broken = source_apply.unexplained_changes(source)
    if broken and (unread := source.get("external_runs_unread")):  # one of them may have published the change
        return out("unavailable", [*broken, *(f"{e['input']}: {e['reason']}" for e in unread)],
                   f"kai verify-source {name}", **evidence)
    if not source["original_unchanged"] or source["manifest_problems"] or source["source_root_problem"]:
        broken.append("source manifest or original/ is not intact")
    if "conflict" in states:
        broken.append("a published file was changed or put back afterwards")
    folders = {str(parent) for p in closed for parent in Path(p).parents}  # as in unexplained_changes
    if any(c not in closed and str(Path(c)) not in folders for c in broken):
        return out("conflict", broken, f"kai verify-source {name}", **evidence)
    if broken:
        return out("unavailable", [f"{c}: published by closed run {closed[c]}, whose archived record is not "
                                   "validated" for c in broken if c in closed], f"kai verify-source {name}", **evidence)
    finished = final == "PASS" and states <= {"published", "superseded"}
    if later := {e["run"] for e in source.get("explained_external_applies", [])}:
        if finished and later <= runs:
            return out("completed_then_superseded", [f"source published later by {r}" for r in sorted(later)],
                       **evidence)
        return out("successor_required", [f"source published by {r}" + ("" if r in runs else ", outside this campaign")
                                          for r in sorted(later)],
                   f'kai start "{lifecycle._source(run.meta)}" --new --successor-of {name} --reason "<why>"',
                   **evidence)
    if finished:
        return out("completed", [], **evidence)
    if final == "FAIL":
        return out("final_failed", ["the latest final verdict is FAIL"],
                   f"kai {'report' if run.kind == 'project' else 'status'} {name}", **evidence)
    if final == "PASS" and states <= {"published", "pending"}:
        if waiting:
            return out("waiting", [f"needs {i}" for i in waiting], **evidence)
        files = " ".join(f'"{p["file"]}"' for p in publications if p["state"] == "pending")
        return out("approval_required", ["publication needs the user's approval for these files"],
                   f'kai source-apply {name} {files} --approval "<user\'s exact approval>" --dry-run', **evidence)
    why += [f"{p['file']}: {p['state']}" for p in publications if p["state"] in ("unchanged", "missing_in_work")]
    again = why and set(why) <= {_NOT_VERIFIED, _LIBRARY_CHANGED}  # only a new final answers these
    return out("in_progress", why, f"kai final {name}" if again else observed["hint"]["command"], **evidence)


def _unit(unit: dict, runs: set, waiting: list[str]) -> dict:
    name = unit["run"]
    if not (lifecycle.RUNS / name).exists() and (closed := lifecycle.ARCHIVE / name / "close.json").is_file():
        record = core.read_json(closed)
        return {"state": "closed", "reasons": [f"closed as {record.get('status')}; its archived records are not "
                                               "validated here, so units that need it are not released"], "next": None}
    if "start" in unit and (pending := _start(unit)):
        state, reason = pending
        if state == "start_required" and waiting:
            return {"state": "waiting", "reasons": [f"needs {i}" for i in waiting], "next": None}
        return {"state": state, "reasons": [reason],
                "next": {"command": "kai job submit --request -", "request": unit["start"]}
                if state == "start_required" else None}
    return _assess(unit, runs, waiting)


def status(spec: dict) -> dict:
    spec = validate(spec)
    runs, states, todo = {u["run"] for u in spec["units"]}, {}, spec["units"]
    while todo:  # needs first; validate() refused cycles
        for unit in [u for u in todo if set(u["needs"]) <= set(states)]:
            waiting = [i for i in unit["needs"] if states[i]["state"] not in COMPLETE]
            try:
                states[unit["id"]] = _unit(unit, runs, waiting)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                states[unit["id"]] = {"state": "unavailable", "reasons": [f"unreadable evidence: {exc}"], "next": None}
        todo = [u for u in todo if u["id"] not in states]
    return {"schema": STATUS_SCHEMA, "purpose": spec["purpose"], "at": core.now(),
            "complete": all(s["state"] in COMPLETE for s in states.values()),
            "units": [{"id": u["id"], "run": u["run"], "needs": u["needs"], **states[u["id"]]}
                      for u in spec["units"]],
            "note": "derived from the runs at this moment; `next` is a suggestion and carries no approval"}


def cmd_campaign(a) -> int:
    from .jobs import _print, load_document
    return _print(lambda: load_document(a.spec, status))
