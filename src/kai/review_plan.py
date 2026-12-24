"""Run-local review packets. Only the coordinator writes a plan or publishes a gated merge."""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import secrets
import stat

from . import core
from .edit import WIN_DEVICE_RE
from .run import Run, _plain_rel

SCHEMA = "kai.review-plan/1"
ERRORS = (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError, RecursionError)


def add_parser(sub):
    cmd = sub.add_parser("review", help="prepare a hash-bound schematic review packet")
    commands = cmd.add_subparsers(dest="review_cmd", required=True)
    plan = commands.add_parser("plan", help="prepare review targets, snapshots and per-group result templates")
    plan.add_argument("run")
    plan.add_argument("--spec", help="run-relative review/*.json with items containing ref, requirement, "
                      "source, groups and optional pin, unit, required, basis (schematic or pcb)")
    plan.add_argument("--reuse-from", metavar="PLAN_ID",
                      help="carry eligible groups from the last fully merged active plan, inheriting its scope")
    plan.add_argument("--recheck", action="append", default=[], metavar="GROUP",
                      help="with --reuse-from, require a new submission for this group (repeatable)")
    plan.set_defaults(fn=cmd_plan)
    from .review_images import add_options, cmd_images
    images = commands.add_parser("images", help="render schematic sheet instances or selected PCB layers under scratch/",
                                 epilog="Other pictures: kai review gallery (offline page, before and after), kai pcb render (one "
                                        "selection of a dump with marks), kai cli <run> pcb render (3D view).")
    images.add_argument("run")
    images.add_argument("--formats", choices=("svg", "svg,png"), default="svg,png",
                        help="SVG only or SVG and PNG (default)")
    add_options(images)
    images.set_defaults(fn=cmd_images)
    from . import review_gallery
    review_gallery.add_parser(commands)


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _digest(value):
    data = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def _path(run, rel):
    _check(_plain_rel(rel) and not core.path_hazard(rel)
           and all(not WIN_DEVICE_RE.fullmatch(p) and p == p.rstrip(". ") for p in Path(rel).parts),
           f"invalid run-relative review path: {rel!r}")
    p = run.path / rel
    _check(core.inside_unlinked(p, run.path), f"unsafe review path: {rel}")
    return p


def _read(path, *, expected=...):
    return _read_hashed(path, expected=expected)[0]


def _read_hashed(path, *, expected=...):
    """Bind the proof to the exact bytes parsed, even if a reviewer saves again."""
    def unique(pairs):
        obj = dict(pairs)
        _check(len(obj) == len(pairs), f"duplicate JSON key in {path}")
        return obj
    _check(not core.entry_problem(path), f"unsafe review file: {path}")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected is not ...:
        _check(digest == expected, f"review file changed: {path.name}")
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    _digest(data)  # Reject NaN, Infinity and overflowing numbers before publishing any result.
    return data, digest


def _board_index(board, schematic):
    from .library import parse_sexpr, _children

    def atom(form, name):
        fields = _children(form, name)
        return fields[0][-1] if len(fields) == 1 and len(fields[0]) > 1 else ""

    # KiCad XML starts sheet paths at "/", while some boards retain the
    # schematic root UUID. Only accept that exact prefix, never a suffix match.
    sch, _ = parse_sexpr(schematic.read_text(encoding="utf-8"))
    _check(sch and sch[0] == "kicad_sch", "invalid schematic root")
    root_id = atom(sch, "uuid").lower()
    root, _ = parse_sexpr(board.read_text(encoding="utf-8"))
    _check(root and root[0] == "kicad_pcb", "invalid PCB")
    index = defaultdict(list)
    for fp in _children(root, "footprint"):
        path = atom(fp, "path").lower()
        if path:
            key = path[len(root_id) + 1:] if root_id and path.startswith(f"/{root_id}/") else path
            index[key].append({"path": path, "uuid": atom(fp, "uuid"), "pads": [
                {"number": p[1], "uuid": atom(p, "uuid"), "net": atom(p, "net")}
                for p in _children(fp, "pad")]})
    return index


def _inventory(run, spec):
    nl = _read(_path(run, "reports/netlist-work.parsed.json"))
    components = nl["components"]
    refs = {c["ref"]: c for c in components}
    _check(refs and len(refs) == len(components) and all(_text(r) for r in refs),
           "empty or ambiguous component inventory")
    pins = defaultdict(list)
    for net in nl["nets"]:
        for node in net["nodes"]:
            pins[node["ref"]].append({"pin": node["pin"], "net": net["name"]})
    rows = list(spec)
    assigned = {r["ref"] for r in rows}
    for ref in sorted(refs.keys() - assigned):
        rows.append({"ref": ref, "requirement": "component review", "groups": ["schematic"],
                     "source": "work netlist"})
    board = {}
    if any(r.get("basis") == "pcb" for r in rows):
        files = run.project_files()
        board = _board_index(files["pcb"], files["sch"])
    items, groups, names = {}, defaultdict(list), {}
    paths = Counter(p.lower() for c in components for p in c.get("kiid_paths", []))
    for row in rows:
        ref = row["ref"]
        _check(ref in refs, f"unknown review component: {ref}")
        _check(set(row) <= {"ref", "requirement", "source", "groups", "pin", "basis", "required", "unit"}
               and _text(row.get("requirement")) and _text(row.get("source"))
               and isinstance(row.get("groups"), list) and row["groups"]
               and isinstance(row.get("required", True), bool)
               and row.get("basis", "schematic") in ("schematic", "pcb")
               and ("pin" not in row or _text(row["pin"]))
               and ("unit" not in row or _text(row["unit"])), f"invalid review item for {ref}")
        comp = refs[ref]
        pin = row.get("pin")
        kids = [p.lower() for p in comp.get("kiid_paths", []) if p]
        matched = [p for p in pins[ref] if not pin or p["pin"] == pin]
        _check(not pin or matched, f"unknown review pin {ref}.{pin}")
        target = {"ref": ref, "kiid_paths": kids, "sheet": comp.get("sheetpath"), "pins": matched,
                  "value": comp.get("value"), "mpn": comp.get("mpn"), "footprint": comp.get("footprint"),
                  "dnp": comp.get("dnp"), "exclude_from_bom": comp.get("exclude_from_bom")}
        resolved = bool(kids) and all(paths[p] == 1 for p in kids) and (not pin or len(matched) == 1)
        basis = row.get("basis", "schematic")
        if basis == "pcb":
            fps = [fp for p in kids for fp in board.get(p, [])]
            target["footprints"] = fps
            resolved = resolved and len(fps) == 1 and bool(fps[0]["uuid"])
            if resolved and pin:
                pads = [pad for pad in fps[0]["pads"] if pad["number"] == pin]
                resolved = len(pads) == 1 and bool(pads[0]["uuid"]) and pads[0]["net"] == matched[0]["net"]
        key = _digest([run.path.name, sorted(kids) or [ref], pin, basis, row["requirement"]])
        _check(key not in items, f"duplicate requirement and target for {ref}; assign multiple groups together")
        items[key] = {"required": True, "basis": basis, **row, "target": target, "resolved": resolved}
        for group in row["groups"]:
            _check(_text(group) and len(group) <= 64 and core.LABEL_RE.fullmatch(group)
                   and not WIN_DEVICE_RE.fullmatch(group), f"invalid review group: {group!r}")
            _check(names.setdefault(group.casefold(), group) == group and key not in groups[group],
                   f"duplicate or case-ambiguous group: {group}")
            groups[group].append(key)
    return items, dict(groups)


def _inputs(run, pcb, spec):
    from .export import evidence_file_digest, work_files
    work = work_files(run)
    _check(not work["outside_work"] and all(s["sha256"] for s in work["schematic_sheets"]),
           "missing or unsafe review sheet")
    files = {f"work/{s['path']}": s["sha256"] for s in work["schematic_sheets"]}
    for kind in (("pro", "pcb", "dru") if pcb else ("pro",)):
        f = work[kind]
        files[f"work/{f['path']}"] = f["sha256"]
    paths = ["reports/erc-work.json", "reports/netlist-work.parsed.json", "analysis/manifest.json"]
    current = _read(_path(run, paths[-1]))["current"]
    _check(_plain_rel(current), "invalid happy analysis id")
    paths.append(f"analysis/{current}/schematic.json")
    if pcb:
        paths.append(f"analysis/{current}/pcb.json")
    if spec:
        paths.append(spec)
    d = run.project_files()["dir"] / "datasheets"
    _check(core.inside_unlinked(d, run.path), "unsafe review datasheets folder")
    paths.extend(p.relative_to(run.path).as_posix() for p in d.glob("*.pdf"))
    for rel in paths:
        files[rel] = evidence_file_digest(_path(run, rel), rel)
    return {"files": files, "profile": run.meta.get("profile"), "tools": run.meta.get("tools")}


def _create(run, spec, *, reuse_from=None, recheck=()):
    from . import review_reuse
    from .export import evidence_file_digest
    from .schematic import happy_current, run_erc, run_netlist
    _check(not recheck or reuse_from, "--recheck requires --reuse-from")
    previous = None
    if reuse_from is not None:
        previous = review_reuse.source(run, reuse_from)
        if spec is None:
            spec = previous[0]["spec"]
    rows = []
    if spec is not None:
        p = _path(run, spec)
        _check(p.relative_to(run.path).parts[0] == "review" and p.suffix == ".json",
               "review spec must be a run-relative review/*.json file")
        spec = p.relative_to(run.path).as_posix()
        obj, spec_digest = _read_hashed(p)
        rows = obj["items"]
        _check(set(obj) == {"items"} and isinstance(rows, list) and rows, "expected nonempty items")
    pcb = any(r.get("basis") == "pcb" for r in rows)
    _check(happy_current(run, pcb=pcb), "missing or stale static analysis, rerun kai happy on work")
    run_erc(run)
    run_netlist(run, force=True)
    inputs = _inputs(run, pcb, spec)
    if spec is not None:
        _check(inputs["files"][spec] == spec_digest, "review scope changed during checks, retry planning")
    items, groups = _inventory(run, rows)
    _check(set(recheck) <= groups.keys(), "unknown --recheck group")
    if previous:
        for key, item in previous[0]["items"].items():
            if item["required"]:
                _check(key in items and items[key]["required"] and set(item["groups"]) <= set(items[key]["groups"]),
                       "required items or reviewers removed, explicitly prepare a fresh plan without reuse")
    ident = secrets.token_hex(16)
    rel = f"review/plans/{ident}"
    packet = _path(run, f"scratch/review/{ident}")
    packet.mkdir(parents=True)
    for name, checksum in inputs["files"].items():
        if checksum is None:
            continue
        dest = packet / "inputs" / name
        core.copy_file(_path(run, name), dest)
        _check(evidence_file_digest(dest, name) == checksum, f"review input changed while copying {name}")
        dest.chmod(stat.S_IREAD)
    head = {"plan_id": ident, "input_sha256": _digest(inputs)}
    plan = {"schema": SCHEMA, **head, "run_id": run.path.name, "spec": spec, "pcb": pcb,
            "inputs": inputs, "items": items, "groups": groups}
    path = _path(run, f"{rel}/plan.json")
    submissions = path.parent / "submissions"
    submissions.mkdir(parents=True)
    if previous:
        plan["reuse"] = review_reuse.carry(run, previous, plan, submissions, recheck)
    _check(inputs == _inputs(run, pcb, spec), "review inputs changed during planning")
    for group, keys in groups.items():
        if group in plan.get("reuse", {}).get("groups", {}):
            continue
        results = [{"item_id": key, "outcome": "", "reason": "", "findings": []} for key in keys]
        core.write_json(packet / "templates" / f"{group}.json", {**head, "group": group, "results": results})
    core.write_json(path, plan)
    core.copy_file(path, packet / "plan.json")
    (packet / "plan.json").chmod(stat.S_IREAD)
    run.meta["review_plan"] = {"plan_id": ident, "sha256": core.sha256_file(path)}
    run.save()
    details = _reuse_details(plan)
    run.journal("review-plan", **head, **details)
    return {**head, "path": f"{rel}/plan.json", "packet": packet.relative_to(run.path).as_posix(),
            "submissions": f"{rel}/submissions", "groups": {g: len(keys) for g, keys in groups.items()},
            **details,
            "unresolved": [key for key, item in items.items() if not item["resolved"]]}


def _reuse_details(plan):
    reuse = plan.get("reuse")
    if not reuse:
        return {}
    return {"reused_from": reuse["source_plan_id"], "reused_groups": sorted(reuse["groups"]),
            "pending_groups": sorted(reuse["recheck"]), "recheck_reasons": reuse["recheck"]}


def cmd_plan(a):
    run = Run.resolve(a.run)
    try:
        core.print_json(_create(run, a.spec, reuse_from=a.reuse_from, recheck=a.recheck))
    except ERRORS as exc:
        core.die(f"review plan refused: {exc}")
    return 0


class _ChangedScript(ValueError):
    """An intact plan can be reassessed after a computation dependency changes."""


def _submission(run, path, plan, group, outcomes, proof, citations):
    doc, digest = _read_hashed(path)
    _check(set(doc) == {"plan_id", "input_sha256", "group", "results"} and doc["group"] == group
           and all(doc[k] == plan[k] for k in ("plan_id", "input_sha256")), f"foreign submission: {group}")
    results = doc["results"]
    expected = set(plan["groups"][group])
    _check(isinstance(results, list) and results, f"empty submission: {group}")
    findings = []
    for row in results:
        key = row["item_id"]
        _check(key in expected, f"duplicate or unassigned item in {group}: {key}")
        expected.remove(key)
        item = plan["items"][key]
        value = row["outcome"]
        _check(set(row) == {"item_id", "outcome", "reason", "findings"} and _text(row["reason"])
               and value in ("confirmed", "defect", "unverifiable", "not_applicable")
               and isinstance(row["findings"], list), f"invalid outcome in {group}: {key}")
        outcomes[key].add(value)
        if value in ("confirmed", "defect"):
            _check(row["findings"], f"evidence required for {key}")
        if value == "defect":
            _check(any(f.get("severity") in ("error", "warning") for f in row["findings"]),
                   f"missing defect finding for {key}")
        for f in row["findings"]:
            _check(value != "confirmed" or f.get("severity") == "info", f"contradictory finding: {key}")
            evidence = f["evidence"]
            for field, known in citations.items():
                refs = evidence.get(field, [])
                _check(isinstance(refs, list) and all(_text(r) and r in known for r in refs),
                       f"wrong target in {field} for {key}, use exact names from the bound netlist")
            ref, pin = item["ref"], item.get("pin")
            pins = evidence.get("pins", [])
            anchored = (f"{ref}.{pin}" in pins if pin else
                        ref in evidence.get("components", []) or any(p.startswith(ref + ".") for p in pins))
            _check(anchored and (evidence.get("datasheet") or evidence.get("computation")),
                   f"missing evidence or wrong target for {key}")
            script = (evidence.get("computation") or {}).get("script")
            if script:
                p = _path(run, script)
                _check(p.is_relative_to(run.path / "analysis" / "helpers") and not core.entry_problem(p),
                       "computation script must be a plain file under analysis/helpers/")
                try:
                    proof["scripts"][script] = core.sha256_file(p)
                except FileNotFoundError as exc:
                    raise _ChangedScript(f"missing computation script: {script}") from exc
            findings.append({**f, "review_item": key})
    _check(not expected, f"missing items in {group}: {sorted(expected)}")
    proof["submissions"][group] = digest
    reused = plan.get("reuse", {}).get("groups", {}).get(group)
    if reused:
        _check(reused["sha256"] == proof["submissions"][group],
               f"reused evidence changed for {group}, prepare a fresh review")
        if any(proof["scripts"].get(s) != h for s, h in reused["scripts"].items()):
            raise _ChangedScript(f"reused computation script changed for {group}, prepare a fresh review")
    return findings


def _active_plan(run):
    active = run.meta["review_plan"]
    ident = active["plan_id"]
    _check(re.fullmatch("[0-9a-f]{32}", ident), "invalid plan id")
    rel = f"review/plans/{ident}"
    path = _path(run, f"{rel}/plan.json")
    plan = _read(path, expected=active["sha256"])
    _check(plan["schema"] == SCHEMA and plan["plan_id"] == ident and plan["run_id"] == run.path.name
           and plan["groups"] and plan["items"] and _digest(plan["inputs"]) == plan["input_sha256"],
           "invalid or foreign review plan")
    return plan


def _review_content(inputs):
    """Compare analysis by role while preserving the exact original packet for merge checks."""
    files = {}
    for path, digest in inputs["files"].items():
        if path == "analysis/manifest.json":
            continue
        if path.startswith("analysis/"):
            path = "analysis/" + Path(path).name
        files[path] = digest
    return {**inputs, "files": files}


def _inspect(run, *, merging=False, summary=None):
    active = run.meta["review_plan"]
    plan = _active_plan(run)
    ident = plan["plan_id"]
    rel = f"review/plans/{ident}"
    result = {"plan_id": ident, "path": f"{rel}/plan.json", "complete": False, "reasons": [],
              **_reuse_details(plan)}
    before = plan["inputs"]
    live = _inputs(run, plan["pcb"], plan["spec"])
    from .schematic import happy_current
    if before != live and (_review_content(before) != _review_content(live)
                           or not happy_current(run, pcb=plan["pcb"])):
        changed = [f for f in sorted(before["files"].keys() | live["files"].keys())
                   if before["files"].get(f) != live["files"].get(f)]
        return {**result, "state": "stale", "reasons": ["review inputs changed"], "changed": changed}, {}, {}
    folder = _path(run, f"{rel}/submissions")
    actual = {p.name for p in folder.iterdir()}
    expected = {f"{g}.json" for g in plan["groups"]}
    _check(not actual - expected, f"unexpected review submissions: {sorted(actual - expected)}")
    if "reuse" in plan:
        result["pending_groups"] = sorted(n[:-5] for n in expected - actual)
    if expected - actual:
        return {**result, "state": "pending", "reasons": ["missing review submissions"],
                "missing": sorted(expected - actual)}, {}, {}
    if merging:
        from .export import evidence_file_digest
        packet = f"scratch/review/{ident}"
        _check(core.sha256_file(_path(run, f"{packet}/plan.json")) == active["sha256"], "packet plan changed")
        for name, digest in before["files"].items():
            if digest:
                _check(evidence_file_digest(_path(run, f"{packet}/inputs/{name}"), name) == digest,
                       f"review packet input changed: {name}")
    proof = {**active, "input_sha256": plan["input_sha256"], "scripts": {}, "submissions": {}}
    outcomes = defaultdict(set)
    netlist = _read(_path(run, "reports/netlist-work.parsed.json"))
    citations = {"components": {c["ref"] for c in netlist["components"]},
                 "nets": {n["name"] for n in netlist["nets"]},
                 "pins": {f"{node['ref']}.{node['pin']}" for n in netlist["nets"] for node in n["nodes"]}}
    previous = {}
    if not merging:
        if summary is None:
            report = _path(run, "reports/deep-review-summary.json")
            summary = _read(report) if report.exists() else {}
        previous = summary.get("review_plan", {})
    try:
        parts = {g: _submission(run, _path(run, f"{rel}/submissions/{g}.json"), plan, g, outcomes, proof, citations)
                 for g in plan["groups"]}
    except _ChangedScript as exc:
        if previous.get("plan_id") != ident:
            raise
        return {**result, "state": "stale", "reasons": [str(exc)]}, {}, {}
    for key, item in plan["items"].items():
        values = outcomes[key]
        _check(values, f"no review for {key}")
        _check(len(values) == 1, f"conflicting review for {key}: {sorted(values)}")
        if item["required"] and (not item["resolved"] or values & {"unverifiable", "not_applicable"}):
            result["reasons"].append(f"required review incomplete: {key}")
    if not any(parts.values()):
        result["reasons"].append("no findings submitted")
    proof["incomplete"] = result["reasons"].copy()
    result["state"] = "ready"
    if previous.get("plan_id") == ident:
        from .export import review_bound_inputs
        unverified = summary.get("error") or summary.get("quarantined") or summary.get("partial_evidence")
        bound = summary.get("bound_inputs") == review_bound_inputs(run)
        if (bound and (unverified or previous.get("incomplete") or not summary.get("verified"))
                and previous.get("submissions") != proof["submissions"] and not result["reasons"]
                and all(previous.get(k) == proof[k] for k in ("sha256", "input_sha256"))):
            # A corrected submission is ready to check again. No decision carries over.
            return result, parts, proof
        if previous != proof or not bound:
            result.update(state="stale", reasons=["review evidence, submissions or scripts changed"])
        else:
            if unverified:
                result["reasons"].append("unverified review evidence")
            if not summary.get("verified"):
                result["reasons"].append("no verified findings")
            complete = not result["reasons"]
            result.update(state="merged" if complete else "incomplete", complete=complete)
    return result, parts, proof


def status(run, summary=None):
    """Read live plan validity. Never run a tool, update a file or depend on scratch after merge."""
    if "review_plan" not in run.meta:
        return None
    try:
        return _inspect(run, summary=summary)[0]
    except ERRORS as exc:
        return {"state": "invalid", "complete": False, "reasons": [str(exc)]}


def require_complete(run, summary):
    state = status(run, summary)
    if state is None:
        if "review_plan" in summary:
            core.die("review plan metadata missing")
    elif not state["complete"]:
        core.die(f"review plan {state['state']}: {state['reasons']}; follow `kai status <run> --next` to complete or renew it before PASS")


def for_merge(run, plan_id):
    """The legacy parts directory is never consulted for a planned review."""
    if plan_id is None and "review_plan" not in run.meta:
        return None
    try:
        _check(plan_id and plan_id == run.meta.get("review_plan", {}).get("plan_id"),
               "expected --plan-id matching the active review plan")
        state, parts, proof = _inspect(run, merging=True)
        _check(state["state"] == "ready", f"{state['state']}: {state['reasons']} {state.get('missing', [])}")
        _check(any(parts.values()), "no findings submitted")
        return parts, proof
    except ERRORS as exc:
        core.die(f"review merge refused: {exc}")
