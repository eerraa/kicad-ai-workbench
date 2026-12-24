"""Run-local orchestration of KiCad canonical geometry extraction.

Callers own the run lock. No CLI registration or acceptance authority lives here.
Even work inputs are materialized with their adjacent project/rules in a private
scratch directory, so KiCad never opens work/original/source files for execution.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import time
from uuid import UUID

from .pcb_contract import ContractError, result_envelope, validate_geometry, validate_hashes


MODEL_VERSION = "kai.pcb-snapshot/1"


@dataclass(frozen=True)
class Snapshot:
    """Artifact locations plus the validated execution envelope."""

    output_dir: Path
    result: dict
    geometry_path: Path | None


def validate_request(*, input_hashes, fills, tolerance, simulated_removals):
    """Shared .venv/KiCad request checks; no pcbnew or run I/O imports."""
    validate_hashes(input_hashes)
    if fills not in ("saved", "refill", "both"):
        raise ContractError("/fills", "expected saved, refill or both")
    if (isinstance(tolerance, bool) or not isinstance(tolerance, (int, float))
            or not 0.000001 <= tolerance <= 2147.483647):
        raise ContractError("/tolerance", "expected finite mm tolerance representable in KiCad integer nanometres")
    if not isinstance(simulated_removals, (list, tuple)):
        raise ContractError("/simulated_removals", "expected full UUID list")
    seen = set()
    for uid in simulated_removals:
        try:
            valid = isinstance(uid, str) and str(UUID(uid)) == uid.lower()
        except ValueError:
            valid = False
        if not valid or uid.lower() in seen:
            raise ContractError("/simulated_removals", "expected unique full UUIDs")
        seen.add(uid.lower())
    if simulated_removals and fills == "saved":
        raise ContractError("/fills", "counterfactual removals require refill or both")


def snapshot(run, selector="work", *, fills="saved", tolerance=0.005,
             simulated_removals=(), expected_hashes=None, label="dump", timeout=600) -> Snapshot:
    """Extract a selected board via KICAD_PY; return paths and result envelope.

    Output: scratch/pcb/<label>-<unique>/{input/*,request.json,extract.log,
    result.json,geometry.json}. Unsupported geometry instead produces
    geometry.partial.json and an incomplete envelope (ok=false, data=null).
    Execution errors/timeouts produce only result.json plus request/log/input.
    Unsafe paths/stale inputs/invalid caller parameters raise ContractError or
    PCBIOError before launching. All successful and partial geometry is validated.
    """
    from . import core, pcb_io

    started = time.monotonic()
    board = pcb_io.resolve_board(run, selector, expected_hashes=expected_hashes)
    hashes = pcb_io.input_hashes(run, board)
    request = {"input_hashes": hashes, "fills": fills, "tolerance": tolerance,
               "simulated_removals": list(simulated_removals) if isinstance(simulated_removals, tuple)
               else simulated_removals}
    validate_request(**request)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < math.inf:
        raise ContractError("/timeout", "expected finite positive seconds")
    output = pcb_io.allocate_output(run, label)
    inputs = output / "input"
    inputs.mkdir()
    materialized = inputs / board.name
    for role, suffix in (("board", ".kicad_pcb"), ("project", ".kicad_pro"), ("rules", ".kicad_dru")):
        if hashes[role] is not None:
            core.copy_file(board.with_suffix(suffix), materialized.with_suffix(suffix))
    pcb_io.check_input_hashes(run, board, hashes)
    pcb_io.check_input_hashes(run, materialized, hashes)

    def new_file(name):
        return pcb_io.fresh_scratch_file(run, (output / name).relative_to(run.path).as_posix())

    request_file = new_file("request.json")
    core.write_json(request_file, request)
    raw_file = new_file("extracted.json")
    log_file = new_file("extract.log")
    parameters = {"board": selector, "fills": fills, "tolerance": tolerance,
                  "simulated_removals": request["simulated_removals"],
                  "counterfactual": bool(simulated_removals), "timeout": timeout}
    from .kicad_backend import get_backend
    geometry, completeness, warnings, errors = None, "complete", [], []
    tool_version = MODEL_VERSION + "; kicad_ops sha256=" + core.sha256_file(core.OPS)
    tool_version += "; pcb_geometry_ops sha256=" + core.sha256_file(core.OPS.with_name("pcb_geometry_ops.py"))
    tool_version += "; " + get_backend().provenance_tag()
    temporary = pcb_io.allocate_temp(run, "pcb-snapshot")
    try:
        res = get_backend().extract_geometry(
            materialized, request_file, raw_file,
            cwd=inputs, timeout=timeout, log=log_file,
            env={"TEMP": str(temporary), "TMP": str(temporary), "TMPDIR": str(temporary)},
        )
        rc, stderr = res.returncode, res.stderr
        pcb_io.check_input_hashes(run, board, hashes)
        pcb_io.check_input_hashes(run, materialized, hashes)
        if rc:
            completeness = "timed_out" if rc == 124 else "error"
            errors.append({"path": "/extraction", "reason": f"KiCad extraction exited {rc}: {stderr.strip()}"})
        else:
            geometry = core.read_json(raw_file)
            validate_geometry(geometry, required_kinds=())
            if geometry["provenance"]["input_hashes"] != hashes:
                raise ContractError("/provenance/input_hashes", "extractor returned different input hashes")
            if geometry["unsupported"]:
                completeness = "incomplete"
                warnings.extend(f"{u['kind']} {u['id']}: {u['reason']}" for u in geometry["unsupported"])
            if simulated_removals:
                warnings.append("Counterfactual: saved fills precede removals; only refilled fills include their effect.")
    except (OSError, ValueError, OverflowError) as exc:
        geometry, completeness = None, "error"
        errors.append({"path": getattr(exc, "path", "/extraction"), "reason": str(exc)})
    finally:
        if os.path.lexists(temporary):
            try:
                core.remove_tree(temporary, run.path)
            except Exception as exc:
                if not errors:
                    warnings.append(f"failed to remove snapshot temp folder {temporary.name}: {exc}")
    result = result_envelope(
        schema_version="kai.pcb-geometry/1", model_version=MODEL_VERSION, tool_version=tool_version,
        input_hashes=hashes, parameters=parameters, elapsed_s=time.monotonic() - started,
        data=geometry, completeness=completeness, warnings=warnings, errors=errors,
    )
    geometry_path = None
    if geometry is not None:
        geometry_path = new_file("geometry.json" if result["ok"] else "geometry.partial.json")
        core.write_json(geometry_path, geometry)
    core.write_json(new_file("result.json"), result)
    return Snapshot(output, result, geometry_path)
