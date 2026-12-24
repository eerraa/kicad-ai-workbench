"""Single-net kicad-tools experiment. Never creates a candidate or an edit."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time

from . import board, core, edit, pcb_aux, pcb_aux_worker, pcb_io, pcb_snapshot
from .operation_context import operation_scope
from .pcb_connectivity import connectivity
from .pcb_contract import ContractError, result_envelope
from .pcb_drc_diff import drc_diff
from .pcb_query import Budgets


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _added_only(before, after, net, raw):
    """Require the complete original board form, plus only identifiable new segments and vias."""
    from .library import parse_sexpr
    def nodes(path):
        _require(path.stat().st_size <= 32 * 1024**2, "board exceeds the experiment size limit")
        tree, _ = parse_sexpr(path.read_text(encoding="utf-8"))
        _require(tree and tree[0] == "kicad_pcb", "invalid board document")
        return tree[1:]
    original = nodes(before)
    additions = {"segment": [], "via": []}
    index = 0
    for node in nodes(after):
        if index < len(original) and node == original[index]:
            index += 1
            continue
        _require(node[0] in additions, "out-of-scope change to the board")
        uuids = [x[1] for x in node[1:] if isinstance(x, list) and x[0] == "uuid"]
        _require(len(uuids) == 1, "new copper lacks a unique UUID")
        additions[node[0]].append(uuids[0].lower())
    _require(index == len(original), "existing board content changed or removed")
    _require(any(additions.values()), f"no new copper on {net}")
    for kind, key in (("segment", "segments_written"), ("via", "vias_written")):
        _require(len(additions[kind]) == raw[key], f"{kind} write count mismatch")
    return additions


def _check_saved(result, output, net, stderr):
    _require(result.get("success") is True and result.get("partial") is False, "router failed or partially connected")
    _require(result.get("net_name") == net, "mismatched net in router result")
    _require(result.get("warnings") == [] and not stderr.strip(), "router warnings require review")
    _require(not result.get("error_message") and not result.get("violations"), "router reports violations or an error")
    _require(result.get("output_path") == str(output) and output.is_file() and output.stat().st_size,
             "router did not save a new board")
    for key in ("segment", "via"):
        written = result[key + "s_written"]
        duplicate = result[key + "s_deduplicated"]
        _require(written + duplicate == result[key + "_count"], f"not all {key}s were persisted")


def _check_connectivity(base, routed, net, additions, budget):
    original_pads = {p["id"] for p in base["pads"] if p["net"] == net}
    _require(len(original_pads) >= 2, "need at least two physical pad endpoints")
    for kind, items in (("segment", "tracks"), ("via", "vias")):
        old_ids = {i["id"].lower() for i in base[items]}
        new_items = [i for i in routed[items] if i["id"].lower() not in old_ids]
        _require(all(i["net"] == net for i in new_items), "new copper outside requested net")
        _require(sorted(i["id"].lower() for i in new_items) == sorted(additions[kind]),
                 "new copper identities differ after KiCad reload")
    evidence = {}
    for side, geometry in (("before", base), ("after", routed)):
        connected = connectivity(geometry, fills="refilled", zone_fills=True, nets=[net], budgets=budget())
        _require(connected["ok"], f"{side} connectivity evidence is incomplete")
        target = connected["data"]["nets"][net]
        _require(not target["pads_without_copper"] and not target["non_plated_multilayer"],
                 "ambiguous physical pad evidence")
        components = target["components"]
        _require({p["id"] for c in components for p in c["pads"]} == original_pads,
                 "target pad identity changed")
        evidence[side] = [[p["id"] for p in c["pads"]] for c in components if c["pads"]]
    _require(len(evidence["before"]) > 1, "net was already connected")
    _require(len(components) == 1 and not target["dangling"], "disconnected, isolated or dangling output copper")
    return evidence


def _check_drc(folder, boards, budget, data):
    reports = []
    for side, path in boards.items():
        result = board.run_drc(path, folder, side, strict_evidence=True)
        data["summary"]["drc_" + side] = {k: result[k] for k in ("by_severity", "unconnected_count", "parity_count")}
        reports.append(folder / f"drc-{side}.raw.json")
    diff = drc_diff(*reports, budgets=budget())
    data["drc_diff"] = diff
    _require(diff["ok"], "incomplete DRC comparison")
    findings = diff["data"]
    _require(not findings["added"], "new KiCad DRC findings")
    _require(not findings["ignored_checks"]["added"] and not findings["ignored_checks"]["removed"],
             "changed DRC checks")
    endpoints = set(data["pad_components"]["after"][0])
    _require(any(r["category"] == "unconnected_items" and r["status"] == "active"
                 and endpoints.intersection(r["item_uuids"]) for r in findings["removed"]),
             "no independently confirmed reduction in open connections on the requested net")
    after = core.read_json(reports[-1])
    _require(not any(i["uuid"] in endpoints for r in after["unconnected_items"] for i in r["items"]),
             "KiCad still reports open connections on the requested pads")


def reviewed_critical_nets(run):
    """(nets, file SHA-256) of a reviewed critical-nets.json; a missing or merely proposed one is refused."""
    critical = pcb_io._safe(run, run.path / "critical-nets.json")
    try:
        payload = critical.read_bytes()
        policy = json.loads(payload)
    except (ValueError, OSError) as exc:
        raise ContractError("/critical-nets", f"cannot read critical nets: {exc}") from exc
    if (not isinstance(policy, dict) or not isinstance(policy.get("nets"), dict)
            or str(policy.get("status", "")).upper().startswith("PROPOSED")):
        raise ContractError("/critical-nets", "run kai classify and review critical-nets.json first")
    return policy["nets"], hashlib.sha256(payload).hexdigest()


def _check_source(run, net):
    source = pcb_io.resolve_board(run)
    if not net.strip() or len(net) > 512:
        raise ContractError("/net", "expected one exact net name")
    nets, critical_hash = reviewed_critical_nets(run)
    if net in nets:
        raise ContractError("/net", "critical nets are excluded from this experiment")
    if any(os.path.lexists(p / "project.kct") for p in (source.parent, source.parent.parent)):
        raise ContractError("/project", "cannot reproduce implicit project.kct settings in the isolated worker")
    for suffix in (".kicad_pro", ".kicad_sch"):
        pcb_io._safe(run, source.with_suffix(suffix), required=True)
    return source, critical_hash


def _project_files(run):
    root = run.tree("work")
    files = edit.tree_files(root, run.meta["copied_dirs"])
    for path in files.values():
        pcb_io._safe(run, path, required=True)
        _require(path.is_relative_to(root), "project file outside work")
    return files


def _run(run, folder, source, hashes, params, data, operation):
    net = params["net_name"]

    def budget():
        return Budgets(timeout_s=operation.allowance(300))

    files = _project_files(run)
    project = edit.tree_hashes(files)
    data["project_sha256"] = project
    board_rel = source.relative_to(run.tree("work")).as_posix()
    boards = {}
    for side in ("before", "after"):
        for rel, path in files.items():
            operation.allowance(None)
            if side == "after" and rel == board_rel:
                continue
            destination = pcb_io._safe(run, folder / side / rel)
            core.copy_file(path, destination)
            _require(core.sha256_file(destination) == project[rel], "project changed during materialization")
        boards[side] = folder / side / board_rel
    facts = board.board_facts(boards["before"], folder / "facts.json")
    pads = [p for fp in facts["footprints"] for p in fp["pads"] if p["net"] == net]
    _require(len(pads) >= 2 and all(p.get("inside_outline") is True for p in pads),
             "target needs at least two pads with confirmed placement inside Edge.Cuts")
    rc, stdout, stderr = pcb_aux.launch(run, folder, board=source, hashes=hashes,
                                       calls={"route_net_auto": params}, timeout=operation.allowance(3600),
                                       experiment=True)
    data["worker_stderr"] = stderr[-2048:]
    if rc == 124:
        raise TimeoutError("experimental router timed out")
    _require(rc == 0, stderr.strip()[-500:] or f"worker exited with code {rc}")
    record = json.loads(stdout)
    _require(record["tool"] == "route_net_auto" and "result" in record, record.get("error") or "invalid response")
    raw = data["raw"] = record["result"]
    trial = pcb_io._safe(run, folder / "trial/board.kicad_pcb")
    _check_saved(raw, trial, net, stderr)
    _require(len(pads) == raw["pads_total"] == raw["pads_connected"], "router pad count mismatch")
    digest = core.sha256_file(trial)
    _require(digest != hashes["board"], "router output is unchanged")
    core.copy_file(trial, boards["after"])
    data["additions"] = _added_only(boards["before"], boards["after"], net, raw)
    data["output_sha256"] = digest
    geometry = {}
    for side, path in boards.items():
        expected = dict(hashes, board=digest) if side == "after" else hashes
        snap = pcb_snapshot.snapshot(run, "scratch:" + path.relative_to(run.path).as_posix(), fills="refill",
                                     expected_hashes=expected, label="experiment-" + side, timeout=operation.allowance(600))
        _require(snap.result["ok"], f"incomplete KiCad {side} geometry")
        geometry[side] = snap.result["data"]
        data[side + "_geometry"] = {"path": snap.geometry_path.relative_to(run.path).as_posix(),
                                    "sha256": core.sha256_file(snap.geometry_path)}
    data["pad_components"] = _check_connectivity(geometry["before"], geometry["after"], net, data["additions"], budget)
    data["summary"]["pad_components"] = {key: len(value) for key, value in data["pad_components"].items()}
    _check_drc(folder, boards, budget, data)
    _require(edit.tree_hashes(_project_files(run)) == project, "project changed during the experiment")
    for side, path in boards.items():
        expected = {**project, board_rel: digest} if side == "after" else project
        actual = edit.tree_hashes(edit.tree_files(folder / side, run.meta["copied_dirs"]))
        _require(actual == expected, f"{side} project changed during verification")
    _require(core.sha256_file(pcb_io._safe(run, trial, required=True)) == digest,
             "trial output changed during verification")
    operation.allowance(None)


def experiment(run, folder: Path, args):
    if args.timeout > 3600 or (args.diagnose_unrouted_budget or 0) > args.timeout:
        raise ContractError("/timeout", "diagnosis must fit within the experiment budget, at most 3600 seconds")
    source, critical_hash = _check_source(run, args.net)
    hashes = pcb_io.input_hashes(run, source)
    params = {"net_name": args.net, "strategy": args.strategy, "enable_repair": not args.no_repair,
              "enable_via_resolution": not args.no_via_resolution,
              "diagnose_unrouted_budget": args.diagnose_unrouted_budget}
    summary = {"net": args.net, "adoptable": False, "evidence_complete": False}
    data = {"summary": summary, "diagnostic_only": True}
    errors, status = [], "complete"
    with operation_scope(run.path, "pcb.route-experiment", deadline_at=time.time() + args.timeout) as (op, _):
        try:
            _run(run, folder, source, hashes, params, data, op)
            _require(_check_source(run, args.net) == (source, critical_hash), "critical-net policy changed")
            summary["evidence_complete"] = True
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, SystemExit) as exc:
            expired = op.deadline is not None and time.monotonic() >= op.deadline
            status = "timed_out" if isinstance(exc, TimeoutError) or expired else "incomplete"
            reason = "KiCad command failed, see logs" if isinstance(exc, SystemExit) else str(exc)
            errors.append({"path": "/experiment", "reason": reason or "incomplete evidence"})
    return result_envelope(
        schema_version="kai.pcb-route-experiment/1", model_version=f"kicad-tools/{pcb_aux_worker.VERSION}",
        tool_version=(f"pcb_experiment sha256={core.sha256_file(Path(__file__))} "
                      f"worker sha256={core.sha256_file(Path(pcb_aux_worker.__file__))}"),
        input_hashes={**hashes, "critical_nets": critical_hash}, parameters={**params, "timeout": args.timeout},
        elapsed_s=time.monotonic() - op.started, completeness=status, errors=errors, data=data,
        warnings=["UNVERIFIED EXPERIMENT. Scratch only. No candidate, acceptance or manufacturing authority."])
