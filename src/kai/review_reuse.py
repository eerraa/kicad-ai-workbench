"""Selective carry-forward of fully reviewed groups. Re-merge still verifies all findings."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re

from . import core
from .review_plan import ERRORS, _active_plan, _check, _digest, _path, _read
from .run import read_journal


def engine_digest():
    """Only match receipts produced by the same review rules and pinned analyzers."""
    modules = [Path(__file__), Path(__file__).with_name("review_plan.py"), Path(__file__).with_name("schematic.py"),
               core.HAPPY_SCRIPTS / "analyze_schematic.py", core.HAPPY_SCRIPTS / "analyze_pcb.py",
               core.HAPPY / "skills/kicad/review/scripts/deep_review_gate.py"]
    return _digest({f.name: core.sha256_file(f) if f.is_file() else None for f in modules})


def source(run, ident):
    """Read the old decision from its receipt. Live design inputs are allowed to have changed."""
    _check(ident == run.meta.get("review_plan", {}).get("plan_id"), "expected the active --reuse-from plan id")
    plan = _active_plan(run)
    receipt = next((e for e in reversed(read_journal(run.path)) if e.get("event") == "review-merge"), {})
    _check(receipt.get("plan_id") == ident and receipt.get("summary_sha256")
           and receipt.get("engine_sha256") == engine_digest(),
           "no matching merge receipt for these review rules, prepare a fresh plan")
    summary = _read(_path(run, "reports/deep-review-summary.json"), expected=receipt["summary_sha256"])
    proof = summary.get("review_plan", {})
    _check(summary.get("source") == "kai review-merge" and summary.get("verified")
           and not any(summary.get(k) for k in ("quarantined", "partial_evidence", "error"))
           and proof.get("plan_id") == ident and proof.get("sha256") == run.meta["review_plan"]["sha256"]
           and proof.get("input_sha256") == plan["input_sha256"] and proof.get("incomplete") == []
           and set(proof["submissions"]) == set(plan["groups"]), "reuse requires a fully verified merge")
    _read(_path(run, "analysis/deep_review.json"), expected=summary["bound_inputs"]["deep_review_sha256"])
    return plan, proof, receipt["summary_sha256"]


def _design_inputs(plan, pcb):
    # The happy manifest indexes historical runs. Compare the actual outputs by role
    # so a new analysis directory alone does not invalidate identical observations.
    files = plan["inputs"]["files"]
    shared = {"profile": plan["inputs"]["profile"], "tools": plan["inputs"]["tools"]}
    for name, checksum in files.items():
        if name.startswith("analysis/"):
            if name.endswith("/schematic.json") or (pcb and name.endswith("/pcb.json")):
                shared[Path(name).name] = checksum
        elif name.startswith("reports/") or name.lower().endswith(".kicad_pro") or (
                pcb and name.lower().endswith((".kicad_pcb", ".kicad_dru"))):
            shared[name] = checksum
    return shared


def _affected_refs(nl, changed, sheet_files):
    """Map changed sheets to instance subtrees, then follow their electrical connectivity.

    Unknown sheet ownership means no safe exclusions. This narrower sheet check
    runs in addition to global ERC, full netlist and analyzer-output checks.
    """
    if not changed:
        return set()
    sources = defaultdict(list)
    for path in sheet_files:
        sources[Path(path).name.casefold()].append(path)
    instances = {}
    for sheet in nl.get("sheets", []):
        key = sheet["tstamps"]
        matches = sources.get(Path(sheet["source"]).name.casefold(), [])
        if not key.startswith("/") or not key.endswith("/") or key in instances or len(matches) != 1:
            return None
        instances[key] = matches[0]
    if set(instances.values()) != sheet_files or "/" not in instances:
        return None
    roots = [k for k, path in instances.items() if path in changed]
    refs = set()
    for component in nl["components"]:
        key = (component.get("sheetpath") or {}).get("tstamps")
        if key not in instances or len(component.get("kiid_paths", [])) != 1:
            return None
        if any(key.startswith(root) for root in roots):
            refs.add(component["ref"])
    adjacent, nets = defaultdict(list), {}
    for i, net in enumerate(nl["nets"]):
        members = {node["ref"] for node in net["nodes"]}
        nets[i] = members
        for ref in members:
            adjacent[ref].append(i)
    queue = list(refs)
    while queue:
        for i in adjacent[queue.pop()]:
            found = nets.pop(i, set()) - refs
            queue.extend(found)
            refs.update(found)
    return refs


def _evidence(group, doc, plan, proof):
    refs, pdfs, scripts = set(), set(), set()
    for row in doc["results"]:
        _check(row["outcome"] in ("confirmed", "defect") and row["findings"],
               "previous assessment was not conclusive")
        item = plan["items"][row["item_id"]]
        _check(item["resolved"] and group in item["groups"], "previous target was unresolved")
        refs.add(item["ref"])
        for finding in row["findings"]:
            ev = finding["evidence"]
            refs.update(ev.get("components", []))
            refs.update(pin.rsplit(".", 1)[0] for pin in ev.get("pins", []))
            for citation in ev.get("datasheet", []):
                mpn = re.sub(r"(?i)\.pdf$", "", citation["mpn"]).strip()
                pdfs.add(re.sub(r"[^A-Za-z0-9_.-]", "_", mpn).casefold() + ".pdf")
            script = (ev.get("computation") or {}).get("script")
            if script:
                _check(proof["scripts"].get(script), "unbound computation script")
                scripts.add(script)
    return refs, pdfs, scripts


def _reuse_group(run, group, old, new, proof, changed, affected, netlist):
    old_hash = proof["submissions"].get(group)
    _check(old_hash and old["groups"].get(group) == new["groups"][group]
           and all(new["items"][k] == old["items"][k] for k in new["groups"][group]),
           "group assignments, requirements or targets changed")
    pcb = any(new["items"][k]["basis"] == "pcb" for k in new["groups"][group])
    before, after = _design_inputs(old, pcb), _design_inputs(new, pcb)
    differences = sorted(key for key in before.keys() | after.keys()
                         if key not in before or key not in after or before[key] != after[key])
    _check(not differences, "changed inputs: " + ", ".join(differences))
    path = _path(run, f"review/plans/{old['plan_id']}/submissions/{group}.json")
    doc = _read(path, expected=old_hash)
    refs, pdfs, scripts = _evidence(group, doc, old, proof)
    if changed:
        sheets = ", ".join(sorted(changed))
        _check(affected is not None and not pcb, f"sheet impact unknown or PCB review required: {sheets}")
        nets = {name for row in doc["results"] for finding in row["findings"]
                for name in finding["evidence"].get("nets", [])}
        refs.update(node["ref"] for net in netlist["nets"] if net["name"] in nets for node in net["nodes"])
        _check(not refs & affected, f"referenced sheet or connected circuit changed: {sheets}")
    files = {}
    for name in sorted(pdfs):
        paths = [p for p in old["inputs"]["files"] if Path(p).name.casefold() == name]
        _check(len(paths) == 1 and old["inputs"]["files"][paths[0]] == new["inputs"]["files"].get(paths[0]),
               f"missing or changed PDF: {name}")
        files[paths[0]] = new["inputs"]["files"][paths[0]]
    for script in sorted(scripts):
        p = _path(run, script)
        _check(not core.entry_problem(p) and p.is_file() and core.sha256_file(p) == proof["scripts"][script],
               f"missing or changed script: {script}")
    doc.update(plan_id=new["plan_id"], input_sha256=new["input_sha256"])
    return doc, {"source_sha256": old_hash, "pdfs": files,
                 "scripts": {s: proof["scripts"][s] for s in sorted(scripts)}}


def carry(run, previous, plan, destination, recheck):
    old, proof, summary_hash = previous
    reused, pending = {}, {}
    before, after = old["inputs"]["files"], plan["inputs"]["files"]
    sheets = {s for s in before.keys() | after.keys() if s.lower().endswith(".kicad_sch")}
    changed = {s for s in sheets if before.get(s) != after.get(s)}
    nl = _read(_path(run, "reports/netlist-work.parsed.json"), expected=after["reports/netlist-work.parsed.json"])
    affected = _affected_refs(nl, changed, sheets)
    for group in sorted(plan["groups"]):
        try:
            _check(group not in recheck, "explicit --recheck")
            doc, origin = _reuse_group(run, group, old, plan, proof, changed, affected, nl)
        except ERRORS as exc:
            pending[group] = str(exc)
            continue
        path = destination / f"{group}.json"
        core.write_json(path, doc)
        reused[group] = {**origin, "sha256": core.sha256_file(path)}
    return {"source_plan_id": old["plan_id"], "source_plan_sha256": proof["sha256"],
            "source_summary_sha256": summary_hash, "groups": reused, "recheck": pending}
