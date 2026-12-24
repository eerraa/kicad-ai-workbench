"""Read-only local PCB diagnostics using a pinned optional kicad-tools worker."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

from . import core, pcb_aux_worker as worker, pcb_io
from .pcb_contract import ContractError, result_envelope


def _weights(values):
    weights = {}
    for entry in values or ():
        name, _, text = entry.partition("=")
        if name in weights or name not in ("overlap", "drc", "boundary", "wirelength", "area"):
            raise ContractError("/weight", "expected unique overlap, drc, boundary, wirelength or area")
        try:
            value = float(text)
        except ValueError:
            raise ContractError("/weight", "expected NAME=VALUE") from None
        if not math.isfinite(value) or value < 0:
            raise ContractError("/weight", "expected a finite nonnegative cost weight")
        weights[name] = value
    return weights or None


def requests(a):
    """Build closed requests from typed CLI options, never accept arbitrary tool names."""
    if a.timeout > 3600:
        raise ContractError("/timeout", "expected at most 3600 seconds")
    if a.pcb_cmd == "placement":
        if a.placement_cmd == "analyze":
            return {
                "placement_analyze": {"check_thermal": not a.skip_thermal,
                                      "check_signal_integrity": not a.skip_signal_integrity,
                                      "check_manufacturing": not a.skip_manufacturing},
                "evaluate_placement": {"weights": _weights(a.weight)},
            }
        if a.limit > 50:
            raise ContractError("/limit", "expected 1-50 suggestions")
        return {"placement_suggestions": {"component": a.component, "max_suggestions": a.limit}}
    if a.pcb_cmd == "clearance":
        return {"measure_clearance": {"item1": a.item, "item2": a.other, "layer": a.layer}}
    if a.pcb_cmd == "mistakes":
        if a.list_categories:
            if a.category is not None or a.severity is not None or a.board != "work":
                raise ContractError("/list_categories", "catalog lookup takes no board filters")
            return {"list_mistake_categories": {}}
        return {"list_mistake_categories": {}, "detect_mistakes": {"category": a.category, "severity": a.severity}}
    if a.pcb_cmd != "inspect":
        raise ContractError("/command", "unsupported diagnostic")
    for key, aspects in (("layer", ("footprints", "zones")), ("reference_prefix", ("footprints",)),
                         ("net_name", ("zones",)), ("unrouted_only", ("nets",)), ("exclude_partial", ("unrouted",))):
        if getattr(a, key) not in (None, False) and a.aspect not in aspects:
            raise ContractError("/" + key, "filter does not apply to the selected aspect")
    if a.aspect == "summary":
        return {"board_summary": {}}
    if a.aspect == "unrouted":
        return {"get_unrouted_nets": {"include_partial": not a.exclude_partial}}
    return {"board_inspect": {"aspect": a.aspect, "layer": a.layer, "reference_prefix": a.reference_prefix,
                              "net_name": a.net_name, "unrouted_only": a.unrouted_only}}


def _summarize(name, raw, options, warnings):
    """Retain source values separately. Never treat a provider default as evidence of coverage."""
    if raw.get("error") or raw.get("success") is False:
        raise ValueError(raw.get("error") or raw.get("error_message") or "analysis failed")
    if name == "placement_analyze":
        skipped = [key.removeprefix("check_") for key, enabled in options.items() if not enabled]
        scores = {key: raw["categories"][key] for key in
                  ("wire_length", "congestion", "thermal", "signal_integrity", "manufacturing")
                  if key not in skipped}
        if skipped:
            warnings.append("Skipped categories score 100 upstream. Do not compare the raw total.")
        warnings.append("Thermal, signal integrity and manufacturing estimates are heuristic.")
        return {"scores": scores, "skipped": skipped, "issue_count": len(raw["issues"]),
                "overall_score": None if skipped else raw["overall_score"]}, not skipped
    if name == "evaluate_placement":
        estimates = raw["wirelength_estimators"]
        warnings.append("Placement cost uses component centres. Neither estimate is routed copper length.")
        return {"cost": raw["score"], "wirelength_estimators": estimates,
                "routed_length_mm": None}, bool(estimates["pads_available"])
    if name == "placement_suggestions":
        warnings.append("Board-relative suggestions require independent checks of the origin, fixed parts and rules.")
        return {"count": raw["count"], "references": [s["reference"] for s in raw["suggestions"]]}, True
    if name == "measure_clearance":
        known = raw["required_clearance_mm"] is not None
        warnings.append("Segment, via and pad model excludes zone copper and does not establish KiCad rule compliance.")
        if not known:
            warnings.append("UNVERIFIABLE: unknown clearance requirement. Ignore upstream passes_rules.")
        return {"min_clearance_mm": raw["min_clearance_mm"], "layer": raw["layer"], "location": raw["location"],
                "required_clearance_mm": raw["required_clearance_mm"],
                "comparison": ("above_or_equal" if raw["passes_rules"] else "below") if known else "UNVERIFIABLE"}, known
    if name == "list_mistake_categories":
        return {"categories": raw["total_categories"], "checks": raw["total_checks"]}, True
    if name == "detect_mistakes":
        missing = [check["check_name"] for check in raw["coverage"] if check["status"] != "ran"]
        covered = bool(raw["coverage"] and not missing and raw["coverage_complete"])
        if not covered:
            warnings.append("Incomplete mistake coverage. See the per-check reasons in the raw result.")
        return {"counts": raw["summary"], "missing": missing, "checks": len(raw["coverage"])}, covered
    if name == "board_summary":
        return {"components": raw["components"]["total_count"], "nets": raw["nets"]["total_nets"],
                "routing_status": raw["routing_status"]}, True
    if name == "get_unrouted_nets":
        return {k: raw[k] for k in ("total_nets", "unrouted_count", "partial_count", "complete_count")}, True
    if name == "board_inspect" and raw["aspect"] == options["aspect"]:
        return {k: raw[k] for k in ("aspect", "count", "summary", "copper_layer_count") if k in raw}, True
    raise ValueError("unexpected analyzer result")


def _collect(calls, rc, stdout, stderr):
    raw, errors, summaries = {}, [], {}
    timings = {}
    warnings = ["Diagnostics only. Use KiCad ERC/DRC and kai acceptance checks for decisions."]
    complete = True
    if rc:
        errors.append({"path": "/worker", "reason": "analysis timed out" if rc == 124 else
                       (stderr.strip()[-1024:] or f"worker exited with code {rc}")})
    lines = stdout.splitlines()
    if len(lines) > len(calls):
        errors.append({"path": "/worker", "reason": "unexpected analyzer output"})
    for index, (name, options) in enumerate(calls.items()):
        error_kind = None
        try:
            if index >= len(lines):
                raise ValueError("no result received")
            record = json.loads(lines[index])
            if record["tool"] != name:
                raise ValueError("unexpected analyzer identity")
            timing = record.get("timing")
            if (isinstance(timing, list) and len(timing) == 2
                    and all(type(t) in (int, float) and 0 <= t < 1e15 for t in timing)):
                timings[name] = timing
            if "error" in record:
                if record.get("error_kind") in ("timeout", "not_found", "validation", "internal"):
                    error_kind = record["error_kind"]
                raise ValueError(record["error"])
            raw[name] = record["result"]
            summary, covered = _summarize(name, raw[name], options, warnings)
            summaries[name] = {"coverage": "ran" if covered else "incomplete", **summary}
            complete &= covered
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            summaries[name] = {"coverage": "failed"}
            if error_kind:
                summaries[name]["error_kind"] = error_kind
            errors.append({"path": "/" + name, "reason": str(exc)[:1024] or "malformed analysis result"})
    status = "complete" if complete else "incomplete"
    if errors:
        status = "timed_out" if rc == 124 else "error"
    return status, {"summary": summaries, "raw": raw, "timings": timings, "diagnostic_only": True}, warnings, errors


def launch(run, folder: Path, *, board, hashes, calls, timeout, experiment=False):
    """Materialize only the three bound inputs and run one fixed worker in a new scratch directory."""
    for options in calls.values():
        for key, value in options.items():
            if isinstance(value, str) and (not value.strip() or len(value) > 512):
                raise ContractError("/" + key, "expected a non-empty name up to 512 characters")
    (folder / "input").mkdir()
    copied = folder / "input" / "board.kicad_pcb"
    for key, suffix in (("board", ".kicad_pcb"), ("project", ".kicad_pro"), ("rules", ".kicad_dru")):
        if hashes[key]:
            core.copy_file(board.with_suffix(suffix), copied.with_suffix(suffix))

    def check_inputs():
        if board is not None:
            pcb_io.check_input_hashes(run, board, hashes)
            pcb_io.check_input_hashes(run, copied, hashes)
        if any((path / "project.kct").exists() for path in (folder, copied.parent)):
            raise ContractError("/input", "unexpected analyzer project settings")

    check_inputs()
    script = Path(worker.__file__).resolve()
    command = [core.VENV_PY, "-I", "-B", "-X", "utf8", script, json.dumps(calls, allow_nan=False)]
    if experiment:
        command.append("--experiment")
    env = {key: str(folder) for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR")}
    env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    rc, out, err, _ = core.run_cmd(command, cwd=folder, timeout=timeout, env=env)
    check_inputs()
    return rc, out, err


def analyze(run, folder: Path, *, selector, calls, timeout):
    started = time.monotonic()
    if calls == {"list_mistake_categories": {}}:
        board = selector = None
        hashes = {"board": None, "project": None, "rules": None}
    else:
        board = pcb_io.resolve_board(run, selector)
        hashes = pcb_io.input_hashes(run, board)
    rc, out, err = launch(run, folder, board=board, hashes=hashes, calls=calls, timeout=timeout)
    status, data, warnings, errors = _collect(calls, rc, out, err)
    return result_envelope(
        schema_version="kai.pcb-analysis/1", model_version=f"kicad-tools/{worker.VERSION}",
        tool_version=f"pcb_aux sha256={core.sha256_file(Path(__file__))} worker sha256={core.sha256_file(Path(worker.__file__))}",
        input_hashes=hashes, parameters={"board": selector, "calls": calls, "timeout": timeout,
                                         "memory_bytes": worker.MEMORY_BYTES, "fills": "saved",
                                         "project_kct": "excluded"},
        elapsed_s=time.monotonic() - started, completeness=status, data=data, warnings=warnings, errors=errors)
