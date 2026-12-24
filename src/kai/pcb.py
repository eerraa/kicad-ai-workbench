"""kai pcb: canonical geometry dumps, PCB diagnostics and the validated scratch builder (skills/kicad-verify-route/references/pcb-tools.md).

    kai pcb dump <run> [--board SELECTOR] [--fills saved|refill|both] [--simulate-remove IDS.json]
    kai pcb placement analyze|suggest <run> [--board SELECTOR]
    kai pcb inspect|mistakes|clearance <run> [--board SELECTOR] ...
    kai pcb route-experiment <run> --net NET [--strategy auto]   # scratch only, never a candidate
    kai pcb query|render|connectivity|coverage|crossings|rails|geodesic <run> --geometry FILE ...
    kai pcb path <run> --geometry GEOMETRY --spec SPEC.json [--base GEOMETRY] --fills saved|refilled
    kai pcb assembly <run> --geometry GEOMETRY [--board SELECTOR] --fills saved|refilled   # profile `assembly`
    kai pcb lands <run> --geometry GEOMETRY [--board SELECTOR] --fills saved|refilled [--refs A,B] [--pads R.N,UUID]
    kai pcb nc-copper <run> --geometry GEOMETRY --fills saved|refilled   # copper on no-connect nets, review only
    kai pcb diff|bends|proximity <run> --base GEOMETRY --new GEOMETRY ...
    kai pcb assign <run> --geometry GEOMETRY --spec ASSIGN.json   # estimates only, nothing is changed
    kai pcb assign-check <run> --result ASSIGN_RESULT --candidate P1 --edit LABEL   # compares a checked edit
    kai pcb drc-diff <run> --base-report FILE --new-report FILE
    kai pcb build <run> <label> --spec DELTA.json [--continue] [--strict]
    kai pcb relink <run> <label> [--continue] [--apply PLAN_SHA256]   # without --apply: preview only
    kai pcb script <run> <label> --script FILE [--timeout S]

Every subcommand takes a project run (library runs are refused like other project commands) and holds the
run lock (re-entrant: cli.main may already hold it). File inputs (geometry, specs, reports, deltas) must lie
inside the run, without links or junctions; a kai pcb output folder stands for its result.json. Board
selectors: work, original, edit:<label>, candidate:<id>, scratch:<run-relative path>.

Analysis output goes to a new folder scratch/pcb/<label>-<unique id>/ (result.json, the P1 envelope, plus
render.svg/png or listing.txt); dump writes its snapshot folder there too. build edits only
scratch/edit/<label>/ and runs kai edit's check; applying it to work/ stays `kai edit --apply` after the
user's approval, and routing candidates are adopted only by `kai accept`. Results are diagnostics: they
never set the gate, the final verdict or a release status.

Exit codes: 0 complete result (build: built and checked, even when the gate blocks applying it), 1 a
non-ok result (incomplete, timed out or error; result.json is written) or a build that failed and was
undone, 2 refused before computing (invalid arguments or inputs, unsafe paths, stale hashes, library
run), 3 run locked by another kai command.

Registration (cli.py): `pcb.add_parser(sub)`; cli.main's generic dispatch runs the handler.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
from pathlib import Path

from . import core
from .core import die, print_json
from .lifecycle import refuse_if_closing, run_lock
from .pcb_contract import ContractError
from .run import Run


DUMP_FILLS = ("saved", "refill", "both")  # extraction fill modes (pcb_snapshot)
FILL_STATES = ("saved", "refilled")       # fill state an analysis reads from a geometry
KINDS = ("footprints", "pads", "non_copper_pads", "tracks", "vias", "zones", "copper_graphics")
KIND_ALIASES = {"track": "tracks", "via": "vias", "pad": "pads", "footprint": "footprints",
                "zone": "zones", "non_copper_pad": "non_copper_pads", "copper_graphic": "copper_graphics"}
LISTING_LINES = 200  # query listing lines printed; listing.txt keeps all of them
SUMMARY_KEYS = ("classification", "counts", "totals", "summary", "changed", "not_assessed")


# ------------------------------------------------------------------ argument types

def _number(text: str, *, positive=True) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a number, got {text!r}") from None
    if not math.isfinite(value) or (positive and value <= 0):
        raise argparse.ArgumentTypeError(f"expected a finite number > 0, got {text!r}")
    return value


def _count(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {text!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {text!r}")
    return value


def _window(text: str) -> list:
    from .dispatch import validate_window
    parts = text.split(",")
    values = [_number(p, positive=False) for p in parts] if len(parts) == 4 else None
    try:
        return validate_window(values)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected x0,y0,x1,y1 in mm with x0 < x1 and y0 < y1, got {text!r}") from None


def _names(text: str) -> list:
    """Comma-separated names; an empty entry is the unnamed net ""."""
    return text.split(",")


def _kinds(text: str) -> list:
    values = [KIND_ALIASES.get(v, v) for v in text.split(",")]
    if unknown := sorted(set(values) - set(KINDS) - {"outline"}):
        raise argparse.ArgumentTypeError(f"unknown kinds {unknown}; expected {', '.join(KINDS)} (render: outline)")
    return values


def _limit(text: str) -> tuple:
    from .pcb_lands import MEASURES
    measure, _, value = text.partition("=")
    if measure not in MEASURES:
        raise argparse.ArgumentTypeError(f"expected MEASURE=VALUE with {', '.join(MEASURES)}, got {text!r}")
    return measure, _number(value)


def _formats(text: str) -> list:
    values = text.split(",")
    if not values or set(values) - {"svg", "png"}:
        raise argparse.ArgumentTypeError(f"expected svg, png or svg,png, got {text!r}")
    return values


# ------------------------------------------------------------------ inputs and outputs

def _input(run: Run, value: str, field: str) -> Path:
    from . import pcb_io
    return pcb_io.resolve_json_input(run, value, field=field)


def _read_json(path: Path, field: str):
    """Strict JSON: NaN/Infinity are refused."""
    def constant(name):
        raise ContractError(field, f"non-finite JSON number {name}")
    def pairs(entries):
        out = {}
        for key, value in entries:
            if key in out:
                raise ContractError(field, f"duplicate JSON key {key!r}")
            out[key] = value
        return out
    try:
        return json.loads(path.read_text(encoding="utf-8"), parse_constant=constant, object_pairs_hook=pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError(field, f"invalid JSON: {exc}") from None


def _summary(command: str, result: dict, path: Path) -> dict:
    out = {"command": command, "result": str(path), "ok": result["ok"], "completeness": result["completeness"],
           "schema_version": result["schema_version"], "warnings": result["warnings"], "errors": result["errors"]}
    data = result["data"] or result["partial"] or {}
    for key in SUMMARY_KEYS:
        if key in data:
            out[key] = data[key]
    return out


def _write_result(run: Run, folder: Path, result: dict) -> Path:
    from . import pcb_io
    path = pcb_io.fresh_scratch_file(run, (folder / "result.json").relative_to(run.path).as_posix())
    core.write_json(path, result)
    return path


def _analysis(a, run: Run, compute, *, operation=None, owns_operation=False) -> int:
    """Allocate scratch/pcb/<label>-<id>/, run compute(folder) -> P1 envelope, write result.json, print."""
    from . import pcb_io
    import time
    started = time.time()
    folder = pcb_io.allocate_output(run, a.label or a.pcb_cmd)
    try:
        result = compute(folder)
        if operation is not None:
            operation.begin("result_publication")
        path = _write_result(run, folder, result)
        command = f"kai pcb {a.pcb_cmd}"
        if a.pcb_cmd == "placement":
            command += f" {a.placement_cmd}"
        summary = _summary(command, result, path)
        if a.pcb_cmd in ("placement", "inspect", "mistakes", "clearance", "route-experiment"):
            from .diagnostic_calls import pcb_records
            summary["result_sha256"] = core.sha256_file(path)
            run.journal("pcb-analysis", operation=command, state=result["completeness"],
                        calls=pcb_records(result, started),
                        result_sha256=summary["result_sha256"], result=path.relative_to(run.path).as_posix())
        data = result["data"] or result["partial"] or {}
        if "files" in data:
            summary["files"] = [str(folder / f["name"]) for f in data["files"]]
        if "listing" in data:
            listing = pcb_io.fresh_scratch_file(run, (folder / "listing.txt").relative_to(run.path).as_posix())
            core.write_text(listing, "".join(line + "\n" for line in data["listing"]))
            summary["listing"] = data["listing"][:LISTING_LINES]
            if len(data["listing"]) > LISTING_LINES:
                summary["listing_file"] = str(listing)
        if operation is not None:
            published = operation.artifact(path)
            operation.end(artifacts=[published])
    except BaseException:
        # this command's own new folder, through publication: no render files, empty reservation or
        # result.json without its listing is left
        core.remove_tree(folder, run.path)
        raise
    print_json(summary)
    if owns_operation:
        operation.finish("completed" if result["ok"] else "failed",
                         result={"artifact": published, "completeness": result["completeness"]})
    return 0 if result["ok"] else 1


def _patch_analysis(a, run: Run, compute) -> int:
    from .operation_context import operation_scope
    with operation_scope(run.path, "pcb." + a.pcb_cmd) as (operation, owner):
        return _analysis(a, run, compute, operation=operation, owns_operation=owner)


def _handler(fn):
    """Project-run refusal, the run lock and kai's refusal exit codes around one subcommand."""
    def handle(a) -> int:
        from . import dispatch
        run = Run.resolve(a.run)
        dispatch.validate_run_kind(run, "project", f"kai pcb {a.pcb_cmd}", use_die=True)
        with run_lock(run.path, f"kai pcb {a.pcb_cmd} {a.run}", wait_timeout=getattr(a, "wait_lock", 0)):
            refuse_if_closing(run.path)
            return dispatch.run_pcb_handler(fn, a, run)
    handle.__name__ = fn.__name__
    return handle


# ------------------------------------------------------------------ handlers

def cmd_dump(a, run: Run) -> int:
    from .pcb_snapshot import snapshot
    removals = []
    if a.simulate_remove:
        removals = _read_json(_input(run, a.simulate_remove, "/simulate_remove"), "/simulate_remove")
        if not isinstance(removals, list):
            raise ContractError("/simulate_remove", "expected a JSON array of full UUIDs")
    snap = snapshot(run, a.board, fills=a.fills, tolerance=a.tolerance, simulated_removals=removals,
                    label=a.label or "dump", timeout=a.timeout)
    summary = _summary("kai pcb dump", snap.result, snap.output_dir / "result.json")
    summary["geometry"] = str(snap.geometry_path) if snap.geometry_path else None
    print_json(summary)
    return 0 if snap.result["ok"] else 1


def cmd_auxiliary(a, run: Run) -> int:
    from . import pcb_aux
    calls = pcb_aux.requests(a)
    return _analysis(a, run, lambda folder: pcb_aux.analyze(
        run, folder, selector=a.board, calls=calls, timeout=a.timeout))


def cmd_route_experiment(a, run: Run) -> int:
    from . import pcb_experiment
    return _analysis(a, run, lambda folder: pcb_experiment.experiment(run, folder, a))


def _filters(a) -> dict:
    return {"window": a.window, "layers": a.layers, "nets": a.nets, "exclude_nets": a.exclude_nets,
            "refs": a.refs, "kinds": a.kinds}


def cmd_query(a, run: Run) -> int:
    from . import pcb_query
    geometry = _input(run, a.geometry, "/geometry")
    return _analysis(a, run, lambda folder: pcb_query.query(
        geometry, fills=a.fills, **_filters(a), budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_render(a, run: Run) -> int:
    from . import pcb_query, pcb_render
    geometry = _input(run, a.geometry, "/geometry")
    overlay = _input(run, a.overlay, "/overlay") if a.overlay else None
    highlight = _read_json(_input(run, a.highlight, "/highlight"), "/highlight") if a.highlight else None
    return _analysis(a, run, lambda folder: pcb_render.render(
        geometry, fills=a.fills, px_per_mm=a.px_per_mm, out_dir=folder, formats=a.formats, **_filters(a),
        highlight_refs=a.highlight_refs, highlight=highlight, overlay=overlay,
        budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_diff(a, run: Run) -> int:
    from . import pcb_diff, pcb_query
    base, new = _input(run, a.base, "/base"), _input(run, a.new, "/new")
    return _analysis(a, run, lambda folder: pcb_diff.diff(
        base, new, base_fills=a.base_fills, new_fills=a.new_fills, nets=a.nets, detail=a.detail,
        budgets=pcb_query.Budgets(timeout_s=getattr(a, "timeout", 300))))


def cmd_drc_diff(a, run: Run) -> int:
    from . import pcb_drc_diff, pcb_query
    base, new = _input(run, a.base_report, "/base_report"), _input(run, a.new_report, "/new_report")
    return _analysis(a, run, lambda folder: pcb_drc_diff.drc_diff(
        base, new, budgets=pcb_query.Budgets(timeout_s=getattr(a, "timeout", 300))))


def cmd_delta(a, run: Run) -> int:
    from . import pcb_patch, pcb_query
    base, new = _input(run, a.base, "/base"), _input(run, a.new, "/new")
    return _patch_analysis(a, run, lambda folder: pcb_patch.export_delta(
        base, new, out_dir=folder, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_rebase(a, run: Run) -> int:
    from . import pcb_patch, pcb_query
    spec, onto = _input(run, a.spec, "/spec"), _input(run, a.onto, "/onto")
    return _patch_analysis(a, run, lambda folder: pcb_patch.rebase_delta(
        spec, onto, out_dir=folder, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_connectivity(a, run: Run) -> int:
    from . import pcb_connectivity, pcb_query
    geometry = _input(run, a.geometry, "/geometry")
    return _analysis(a, run, lambda folder: pcb_connectivity.connectivity(
        geometry, fills=a.fills, zone_fills=not a.without_zone_fills, nets=a.nets,
        budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_path(a, run: Run) -> int:
    from . import pcb_path, pcb_query
    geometry, base = _input(run, a.geometry, "/geometry"), _input(run, a.base, "/base") if a.base else None
    spec = pcb_path.validate_spec(_read_json(_input(run, a.spec, "/spec"), "/spec"))
    return _analysis(a, run, lambda folder: pcb_path.path(
        geometry, spec, fills=a.fills, base=base, out_dir=folder, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_coverage(a, run: Run) -> int:
    from . import pcb_coverage, pcb_query
    geometry = _input(run, a.geometry, "/geometry")
    spec = pcb_coverage.validate_spec(_read_json(_input(run, a.spec, "/spec"), "/spec"))
    return _analysis(a, run, lambda folder: pcb_coverage.coverage(
        geometry, spec, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_assembly(a, run: Run) -> int:
    from . import pcb_assembly, pcb_query
    from .profiles import run_profile
    geometry, section = _input(run, a.geometry, "/geometry"), run_profile(run).get("assembly")
    if section is not None:
        pcb_assembly.validate_section(section, "/profile/assembly")
    return _analysis(a, run, lambda folder: pcb_assembly.assembly(
        run, geometry, section, selector=a.board, fills=a.fills, all_models=a.all_models, out_dir=folder,
        budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_lands(a, run: Run) -> int:
    from . import pcb_lands, pcb_query
    from .profiles import run_profile
    geometry, section = _input(run, a.geometry, "/geometry"), run_profile(run).get("assembly")
    if section is not None:
        pcb_lands.validate_section(section, "/profile/assembly")
    return _analysis(a, run, lambda folder: pcb_lands.lands(
        run, geometry, section, selector=a.board, fills=a.fills, refs=a.refs, pads=a.pads, below=dict(a.below),
        out_dir=folder, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_nc_copper(a, run: Run) -> int:
    from . import pcb_nc_copper, pcb_query
    geometry = _input(run, a.geometry, "/geometry")
    return _analysis(a, run, lambda folder: pcb_nc_copper.nc_copper(
        geometry, fills=a.fills, out_dir=folder, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_scope(a, run: Run) -> int:
    from . import pcb_scope, pcb_query
    base, new = _input(run, a.base, "/base"), _input(run, a.new, "/new")
    spec = _read_json(_input(run, a.spec, "/spec"), "/spec")
    pcb_scope.validate_spec(spec)
    edits, problems = pcb_scope.applied_moves(run)

    def compute(folder):
        result = pcb_scope.scope(base, new, spec, edits=edits, budgets=pcb_query.Budgets(timeout_s=a.timeout))
        result["warnings"] += problems
        return result
    return _analysis(a, run, compute)


def cmd_assign(a, run: Run) -> int:
    from . import pcb_assign, pcb_query
    geometry = _input(run, a.geometry, "/geometry")
    spec = pcb_assign.validate_spec(_read_json(_input(run, a.spec, "/spec"), "/spec"))
    critical, digest = pcb_assign.check_run(run, spec)
    return _analysis(a, run, lambda folder: pcb_assign.assign(
        geometry, spec, critical=critical, critical_sha256=digest, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_assign_check(a, run: Run) -> int:
    from . import pcb_assign
    result = _read_json(_input(run, a.result, "/result"), "/result")
    report = pcb_assign.edit_report(run, a.edit)
    return _analysis(a, run, lambda folder: pcb_assign.check_edit(result, a.candidate, report))


def cmd_lock(a, run: Run) -> int:
    from . import edit, pcb_lock
    from .board import UNCLASSIFIED, critical_classified
    ids = _read_json(_input(run, a.ids, "/ids"), "/ids")
    result = pcb_lock.prepare_locks(run, a.label, ids, a.board_sha256)
    print_json({"command": "kai pcb lock", **core.brief(result),
                "selection": str(edit._edit_root(run, a.label) / "lock-selection.json")})
    try:
        notice = None if critical_classified(run) else UNCLASSIFIED
    except (ValueError, AttributeError) as exc:  # the copy is ready: a damaged file is only named
        notice = f"critical-nets.json cannot be read: {exc}"[:240]
    if notice:
        print(f"NOTICE: {notice}")
    print(f"prepared only: kai edit {run.path.name} {a.label} --check --strict; "
          "apply the checked copy with kai edit --apply --strict after approval")
    return 0


def cmd_bends(a, run: Run) -> int:
    from . import pcb_bends, pcb_query
    from .profiles import run_style
    base, new = _input(run, a.base, "/base"), _input(run, a.new, "/new")
    style = run_style(run) if a.style == "profile" else None
    return _analysis(a, run, lambda folder: pcb_bends.bends(
        base, new, base_fills=a.base_fills, new_fills=a.new_fills, style=style,
        budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_geodesic(a, run: Run) -> int:
    from . import pcb_geodesic
    geometry, queries = _input(run, a.geometry, "/geometry"), _input(run, a.queries, "/queries")
    defaults = pcb_geodesic.Budgets()
    budgets = pcb_geodesic.Budgets(max_cells=a.max_cells or defaults.max_cells,
                                   max_bytes=a.max_bytes or defaults.max_bytes, timeout_s=a.timeout)
    backend = {"name": "python"}
    if a.backend == "native":
        try:
            backend = core.native_kernel("geodesic")  # the only way kai selects a native kernel
        except core.NativeKernelError as exc:
            die(f"pcb geodesic refused: {exc}")
    return _analysis(a, run, lambda folder: pcb_geodesic.geodesic(
        geometry, queries, run=run, paths=a.paths, backend=backend, budgets=budgets))


def cmd_proximity(a, run: Run) -> int:
    from . import pcb_query, pcb_sensitive
    base, new, groups = _input(run, a.base, "/base"), _input(run, a.new, "/new"), _input(run, a.groups, "/groups")
    return _analysis(a, run, lambda folder: pcb_sensitive.proximity(
        base, new, groups, base_fills=a.base_fills, new_fills=a.new_fills,
        budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_crossings(a, run: Run) -> int:
    from . import pcb_query, pcb_sensitive
    geometry, groups = _input(run, a.geometry, "/geometry"), _input(run, a.groups, "/groups")
    grouping = _read_json(_input(run, a.grouping, "/grouping"), "/grouping") if a.grouping else None
    return _analysis(a, run, lambda folder: pcb_sensitive.crossings(
        geometry, groups, grouping=grouping, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def cmd_rails(a, run: Run) -> int:
    from . import pcb_query, pcb_sensitive
    geometry = _input(run, a.geometry, "/geometry")
    crossed, spec = _input(run, a.crossings, "/crossings"), _input(run, a.spec, "/spec")
    return _analysis(a, run, lambda folder: pcb_sensitive.rails(
        geometry, crossed, spec, budgets=pcb_query.Budgets(timeout_s=a.timeout)))


def _print_built(run: Run, label: str, built, summary: dict) -> None:
    """Print the summary of a built copy with long lists shortened; summary.json in its record keeps them whole."""
    from . import edit
    from .board import critical_classified
    if not critical_classified(run):
        summary["critical_net_changes"] = None  # not known, unlike an empty list; the edit summary says so
    path = built.record / "summary.json"
    core.write_json(path, summary)
    print_json({k: v if k in ("blocking", "blockers", "warnings") else core.brief(v) for k, v in summary.items()}
               | {"summary": str(path)})
    edit.print_edit_summary(run, built.edit_report)
    print(edit.apply_hint(run, label, built.edit_report))


def cmd_build(a, run: Run) -> int:
    from . import pcb_build
    delta = pcb_build.load_delta(_input(run, a.spec, "/spec"))
    b = pcb_build.build(run, a.label, delta, continue_edit=a.continue_edit, timeout=a.timeout, strict=a.strict)
    data = b.result["data"]
    _print_built(run, a.label, b, {
        "command": "kai pcb build", "label": a.label, "record": str(b.record),
        "result": str(b.record / "result.json"), "edit_report": str(run.reports / f"edit-{a.label}.json"),
        "changes": len(data["changes"]), "generated_ids": data["generated_ids"],
        "locked_changes": data["locked_changes"], "critical_net_changes": data["critical_net_changes"],
        "metadata_changes": b.metadata_changes or [], "locked_metadata_changes": b.locked_metadata_changes or [],
        "blocking": b.blocking, "warnings": b.result["warnings"]})
    return 0


def cmd_sync(a, run: Run) -> int:
    from . import pcb_sync
    outcome = pcb_sync.sync(
        run, a.label, continue_edit=a.continue_edit, dry_run=a.dry_run,
        allow_alias_fpid=bool(getattr(a, "allow_alias_fpid", False)), timeout=a.timeout,
    )
    plan = outcome.plan
    summary = {
        "command": "kai pcb sync",
        "ok": outcome.ok,
        "label": a.label,
        "selector": outcome.selector,
        "dry_run": outcome.dry_run,
        "changed": outcome.changed,
        "idempotent": outcome.idempotent,
        "operations": len(plan.delta["operations"]),
        "new_nets": plan.delta["new_nets"],
        "matched_footprints": plan.matched_count,
        "to_instantiate": plan.to_instantiate,
        "to_update": plan.to_update,
        "preserved_board_only": plan.preserved_board_only,
        "excluded_from_board": plan.excluded_from_board,
        "kept_position_exclusions": plan.kept_position_exclusions,
        "extra_board_footprints": plan.extra_board_footprints,
        "blockers": plan.blockers,
        "warnings": outcome.warnings,
    }
    if outcome.parity is not None:
        summary["parity"] = outcome.parity
    if outcome.build is not None:
        b = outcome.build
        data = b.result["data"]
        summary.update({
            "record": str(b.record),
            "result": str(b.record / "result.json"),
            "edit_report": str(run.reports / f"edit-{a.label}.json"),
            "changes": len(data["changes"]),
            "generated_ids": data["generated_ids"],
            "applied_entries": b.applied_entries or [],
            "locked_changes": data["locked_changes"],
            "metadata_changes": b.metadata_changes or [],
            "locked_metadata_changes": b.locked_metadata_changes or [],
            "critical_net_changes": data["critical_net_changes"],
            "blocking": b.blocking,
        })
        _print_built(run, a.label, b, summary)
    else:  # no build record holds the plan, so it is printed whole
        print_json(summary)
    return outcome.exit_code


def cmd_relink(a, run: Run) -> int:
    from . import pcb_relink
    plan, b = pcb_relink.relink(run, a.label, continue_edit=a.continue_edit, apply=a.apply, timeout=a.timeout)
    summary = {
        "command": "kai pcb relink", "label": a.label, "selector": plan.selector, "changed": b is not None,
        "plan_sha256": plan.digest, "linked_footprints": plan.linked,
        "candidates": plan.candidates, "rejected": plan.rejected}
    if b is None:
        print_json(summary)
        print(pcb_relink.preview_line(plan, run, a.label, a.continue_edit))
        return 0
    _print_built(run, a.label, b, summary | {
        "record": str(b.record), "result": str(b.record / "result.json"),
        "edit_report": str(run.reports / f"edit-{a.label}.json"), "changes": len(b.result["data"]["changes"]),
        "metadata_changes": b.metadata_changes, "locked_metadata_changes": b.locked_metadata_changes,
        "blocking": b.blocking, "warnings": b.result["warnings"]})
    return 0


def _resolve_script_path(run: Run, value: str) -> Path:
    if "\0" in value:
        die("script path contains NUL: not touched")
    if hazard := core.path_hazard(value):
        die(f"script {value} is a {hazard}: not touched")
    path = Path(value)
    if not os.path.lexists(path) and not path.is_absolute():
        path = run.path / path
    if os.path.lexists(path) and core.is_link(path):
        die(f"script {path} is a link or junction: not touched")
    if core._abs_below(path, run.path) and not core.inside_unlinked(path, run.path):
        die(f"script {path} traverses a link or junction inside the run: not touched")
    if not path.is_file():
        die(f"script not found: {path}")
    return path.resolve()


def cmd_script(a, run: Run) -> int:
    from . import edit, pcb_build, pcb_io
    from .kicad_backend import get_backend
    script_src = _resolve_script_path(run, a.script)
    _root, marker, copy_pcb, hashes = edit.prepared_edit_copy(run, a.label, what="pcb script")
    script_dir = pcb_io.allocate_output(run, "script")
    rel_dir = script_dir.relative_to(run.path).as_posix()
    copied_script, log_path, receipt_path = (
        pcb_io.fresh_scratch_file(run, f"{rel_dir}/{name}")
        for name in ("script.py", "script.log", "receipt.json")
    )
    core.copy_file(script_src, copied_script)
    script_sha = core.sha256_file(copied_script)
    temp, keep_temp, receipt = pcb_io.allocate_temp(run, "pcb-script"), False, None
    try:
        in_dir, out_dir, proc_tmp = temp / "input", temp / "output", temp / "proc-tmp"
        for d in (in_dir, out_dir, proc_tmp):
            d.mkdir()
        tmp_board = in_dir / copy_pcb.name
        for role, suffix in (("board", ".kicad_pcb"), ("project", ".kicad_pro"), ("rules", ".kicad_dru")):
            if hashes[role] is not None:
                core.copy_file(copy_pcb.with_suffix(suffix), tmp_board.with_suffix(suffix))
        pcb_io.check_input_hashes(run, tmp_board, hashes)
        tmp_out = core.fresh_output(out_dir / copy_pcb.name, run.path)
        res = get_backend().run_script(
            tmp_board, copied_script, tmp_out, cwd=temp, timeout=a.timeout, log=log_path, runner=core.run_cmd,
            env={"TEMP": str(proc_tmp), "TMP": str(proc_tmp), "TMPDIR": str(proc_tmp)},
        )
        receipt = {
            "schema": "kai.pcb-script/1", "at": core.now(), "label": a.label,
            "source_script": str(script_src), "script": str(copied_script), "script_sha256": script_sha,
            "board_sha256_before": hashes["board"], "board_sha256_after": None,
            "project_sha256": hashes["project"], "rules_sha256": hashes["rules"],
            "timeout_s": a.timeout, "returncode": res.returncode, "timed_out": res.returncode == 124,
            "elapsed_s": round(res.elapsed, 3), "log": str(log_path), "published": False,
        }
        fail = None
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()[-800:]
            fail = (f"script timed out after {a.timeout:g}s" if res.returncode == 124
                    else f"script exited {res.returncode}: {detail}")
        elif not (isinstance(res.payload, dict) and res.payload.get("ok") is True):
            fail = f"script printed no valid result (log: {log_path})"
        elif not tmp_out.is_file() or core.entry_problem(tmp_out):
            fail = f"script produced no valid output PCB (log: {log_path})"
        if fail is not None:
            receipt["error"] = fail
            raise pcb_build.BuildError("/execution", f"{fail} (receipt: {receipt_path})")
        after_sha = core.sha256_file(tmp_out)
        receipt["board_sha256_after"] = after_sha
        for key, dst_key in (("result", "script_result"), ("kicad_version", "kicad_version")):
            if key in res.payload:
                receipt[dst_key] = res.payload[key]
        meta = {"receipt": str(receipt_path), "script": str(copied_script), "script_sha256": script_sha,
                "board_sha256_before": hashes["board"], "board_sha256_after": after_sha,
                "returncode": res.returncode, "elapsed_s": receipt["elapsed_s"]}
        try:
            rep = edit.publish_edit_board(
                run, a.label, copy_pcb, hashes, marker, tmp_out,
                what="pcb script", temp=temp, report_meta=("script", meta),
            )
        except BaseException as exc:
            keep_temp = isinstance(exc, SystemExit) and exc.code == 3
            receipt["error"] = f"{type(exc).__name__}: {exc}"
            raise
        blocking = rep["acceptance"]["blocking"]
        receipt.update(published=True, edit_report=str(run.reports / f"edit-{a.label}.json"), blocking=blocking)
    finally:
        if not keep_temp:
            with contextlib.suppress(OSError, ValueError):
                core.remove_tree(temp, run.path)
        if receipt is not None:
            core.write_json(receipt_path, receipt)
    print_json({"command": "kai pcb script", "label": a.label, **meta,
                "log": str(log_path), "edit_report": receipt["edit_report"], "blocking": blocking})
    edit.print_edit_summary(run, rep)
    print(edit.apply_hint(run, a.label, rep))
    return 0


# ------------------------------------------------------------------ parser

def _run(sp):
    sp.add_argument("run")
    sp.add_argument("--label", help="output folder name prefix under scratch/pcb/ (default: the subcommand)")


def _board(sp):
    _run(sp)
    sp.add_argument("--board", default="work",
                    help="work | original | edit:<label> | candidate:<id> | scratch:<run-relative .kicad_pcb>")


def _auxiliary_parsers(ps):
    def diagnostic(subparsers, name, help_text):
        s = subparsers.add_parser(name, help=help_text, description=help_text + ". "
                                  "Requires optional kicad-tools (setup.ps1 -WithAnalysis). "
                                  "Diagnostics only, no changes to work, acceptance or release.")
        _board(s)
        _timeout(s, 120)
        s.set_defaults(fn=_handler(cmd_auxiliary))
        return s

    placement = ps.add_parser("placement", help="placement diagnostics and suggestions on an isolated copy")
    modes = placement.add_subparsers(dest="placement_cmd", required=True)
    s = diagnostic(modes, "analyze", "Analyze placement quality and report the independent cost breakdown")
    for name in ("thermal", "signal-integrity", "manufacturing"):
        s.add_argument("--skip-" + name, action="store_true", help="mark this check as skipped (incomplete)")
    s.add_argument("--weight", action="append", metavar="NAME=VALUE",
                   help="cost weight for overlap, drc, boundary, wirelength or area (repeatable)")
    s = diagnostic(modes, "suggest", "Rank placement suggestions with rationale, without applying them")
    s.add_argument("--component", help="restrict suggestions to one reference")
    s.add_argument("--limit", type=_count, default=10, help="maximum number of suggestions (1-50)")

    s = diagnostic(ps, "inspect", "Inspect one board aspect with the optional local analyzer")
    s.add_argument("--aspect", choices=("summary", "footprints", "nets", "layers", "design_rules",
                                       "zones", "unrouted"), default="summary")
    s.add_argument("--layer", help="filter footprints or zones")
    s.add_argument("--reference-prefix", help="filter footprints")
    s.add_argument("--net-name", help="filter zones")
    s.add_argument("--unrouted-only", action="store_true", help="filter the nets aspect")
    s.add_argument("--exclude-partial", action="store_true", help="exclude partial nets from the unrouted aspect")

    s = diagnostic(ps, "mistakes", "Report common mistakes, categories and per-check coverage")
    s.add_argument("--list-categories", action="store_true", help="catalog only, no board required")
    s.add_argument("--category", help="restrict the checks to a named category")
    s.add_argument("--severity", choices=("error", "warning", "info"), help="minimum severity to report")

    s = diagnostic(ps, "clearance", "Measure pad, segment and via gaps excluding zone copper")
    s.add_argument("--item", required=True, help="component reference or net")
    s.add_argument("--other", help="second component reference or net (default nearest)")
    s.add_argument("--layer", help="restrict measurements to this layer")

    s = ps.add_parser("route-experiment", help="Try one non-critical work net in scratch (never an adoptable candidate)",
                      description="Experimental kicad-tools routing on a private copy. Requires -WithAnalysis, "
                                  "reviewed critical-nets.json and KiCad. No candidate, work or gate updates.")
    _run(s)
    _timeout(s, 300)
    s.add_argument("--net", required=True, help="one exact net name")
    s.add_argument("--strategy", default="auto",
                   choices=("auto", "global", "escape", "hierarchical", "subgrid", "via_resolution"))
    s.add_argument("--no-repair", action="store_true")
    s.add_argument("--no-via-resolution", action="store_true")
    s.add_argument("--diagnose-unrouted-budget", type=_number, help="optional failure classification budget in seconds")
    s.set_defaults(fn=_handler(cmd_route_experiment))


def _timeout(sp, default):
    sp.add_argument("--timeout", type=_number, default=default,
                    help=f"wall-clock budget in seconds (default {default:g})")


def _filter_opts(sp, *, render=False):
    sp.add_argument("--window", type=_window, metavar="x0,y0,x1,y1", help="closed box in board mm")
    sp.add_argument("--layers", type=_names, metavar="L1,L2", help="copper layers or F.CrtYd,B.CrtYd")
    sp.add_argument("--nets", type=_names, metavar="A,B", help="keep netted items on these nets")
    sp.add_argument("--exclude-nets", type=_names, metavar="A,B", help="drop netted items on these nets")
    sp.add_argument("--refs", type=_names, metavar="R1,U2", help="footprints with these references and their items")
    sp.add_argument("--kinds", type=_kinds, metavar="K1,K2",
                    help=", ".join(KINDS) + (", outline" if render else ""))


def _fills(sp, name="--fills", dest=None, what="fill state read from the geometry", required=True):
    kw = {"dest": dest} if dest else {}
    sp.add_argument(name, required=required, choices=FILL_STATES, help=what, **kw)


def _two(sp):
    sp.add_argument("--base", required=True, metavar="GEOMETRY", help="base canonical geometry (file or dump folder)")
    sp.add_argument("--new", required=True, metavar="GEOMETRY", help="new canonical geometry (file or dump folder)")
    _fills(sp, "--base-fills", "base_fills", "fill state read from the base geometry")
    _fills(sp, "--new-fills", "new_fills", "fill state read from the new geometry")


def add_parser(sub) -> argparse.ArgumentParser:
    """Register `kai pcb` and its subcommands on kai's subparsers; returns the pcb parser."""
    p = sub.add_parser("pcb", help="PCB geometry dumps, diagnostics and the validated scratch builder",
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ps = p.add_subparsers(dest="pcb_cmd", required=True, metavar="SUBCOMMAND")
    _auxiliary_parsers(ps)
    geometry_help = "canonical geometry JSON inside the run (geometry.json, a result.json or a dump folder)"

    s = ps.add_parser("dump", help="extract canonical geometry kai.pcb-geometry/1 of a board",
                      description="KiCad extracts the selected board (copied with its .kicad_pro/.kicad_dru into "
                                  "the output folder first) into scratch/pcb/<label>-<id>/geometry.json; "
                                  "unsupported items give geometry.partial.json and exit 1.")
    _board(s)
    s.add_argument("--fills", default="saved", choices=DUMP_FILLS,
                   help="saved zone fills, refilled in memory, or both (default saved)")
    s.add_argument("--tolerance", type=_number, default=0.005, help="extraction tolerance in mm (default 0.005)")
    s.add_argument("--simulate-remove", metavar="IDS.json",
                   help="JSON array of exact UUIDs removed in memory only (counterfactual; needs refill or both)")
    _timeout(s, 600)
    s.set_defaults(fn=_handler(cmd_dump))

    s = ps.add_parser("query", help="items of a geometry meeting an exact window and filters",
                      description="Exact window intersection (no sampling, no hidden filters); result.json plus "
                                  "listing.txt, one line per item.")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    _fills(s, required=False)
    _filter_opts(s)
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_query))

    s = ps.add_parser("render", help="SVG/PNG picture of the query selection",
                      description="Draws what `kai pcb query` selects (window default: the board outline) into "
                                  "render.svg / render.png; oversized pictures are refused (incomplete). Other pictures: kai "
                                  "review images (whole layers and sheets), kai review gallery (offline page), kai cli <run> "
                                  "pcb render (3D view).")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    _fills(s, required=False)
    _filter_opts(s, render=True)
    s.add_argument("--px-per-mm", type=_number, default=20.0, help="pixels per mm (default 20)")
    s.add_argument("--formats", type=_formats, default=["svg", "png"], help="svg, png or svg,png (default both)")
    s.add_argument("--highlight-refs", type=_names, metavar="R1,U2", help="outline these footprints")
    s.add_argument("--highlight", metavar="FILE",
                   help='JSON {"ids": [UUID], "polylines": [[[x, y], ...]], "labels": [text]}: outline items, draw '
                        'lines in board mm, one optional title per line')
    s.add_argument("--overlay", metavar="DIFF",
                   help="a kai pcb diff result (full detail) of this geometry: changed copper outlined")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_render))

    s = ps.add_parser("diff", help="semantic difference of two geometries (UUID identity and copper geometry)")
    _run(s)
    _two(s)
    s.add_argument("--nets", type=_names, metavar="A,B", help="only items on these nets (either side)")
    s.add_argument("--detail", type=_names, metavar="A,B", help="item entries only for these nets (counts stay)")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_diff))

    s = ps.add_parser("drc-diff", help="identity-matched difference of two KiCad DRC JSON reports",
                      description="Diagnostic only: never replaces the acceptance gate of kai accept/edit --apply.")
    _run(s)
    s.add_argument("--base-report", required=True, help="KiCad 10 DRC JSON report inside the run")
    s.add_argument("--new-report", required=True, help="KiCad 10 DRC JSON report inside the run")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_drc_diff))

    s = ps.add_parser("delta", help="export identity-preserving changes between two complete geometry snapshots")
    _run(s)
    s.add_argument("--base", required=True, help=geometry_help)
    s.add_argument("--new", required=True, help=geometry_help)
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_delta))

    s = ps.add_parser("rebase", help="three-way rebase of a /2 delta; conflicting UUIDs refuse the whole replay")
    _run(s)
    s.add_argument("--spec", required=True, help="kai.pcb-delta/2 file inside the run")
    s.add_argument("--onto", required=True, help=geometry_help)
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_rebase))

    s = ps.add_parser("scope", help="exact scope-local completion (refilled geometry, diagnostic only)")
    _run(s)
    s.add_argument("--base", required=True, help=geometry_help)
    s.add_argument("--new", required=True, help=geometry_help)
    s.add_argument("--spec", required=True, help="kai.pcb-scope/1 JSON inside the run")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_scope))

    s = ps.add_parser("assign", help="estimate controller pin, matrix cell and LED order alternatives (unrouted)",
                      description="Proposes assignments within the declared constraints, with separate cost terms, no "
                                  "ranking and a firmware change proposal. Never writes a schematic or a board.")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help + " of the current work board")
    s.add_argument("--spec", required=True, help="kai.pin-assignment/1 JSON inside the run")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_assign))

    s = ps.add_parser("assign-check", help="compare a checked schematic edit with one candidate of kai pcb assign",
                      description="Compares the pins the last `kai edit --check` found reconnected with the pad nets of "
                                  "the candidate: missing, extra and different pins. Starts no KiCad process.")
    _run(s)
    s.add_argument("--result", required=True, help="kai pcb assign result inside the run (file or output folder)")
    s.add_argument("--candidate", required=True, metavar="P1", help="candidate id in that result")
    s.add_argument("--edit", required=True, metavar="LABEL", help="edit label whose schematic was edited and checked")
    s.set_defaults(fn=_handler(cmd_assign_check))

    s = ps.add_parser("lock", help="prepare exact-UUID copper locks; work remains unchanged")
    s.add_argument("run")
    s.add_argument("label", help="new prepared-edit label")
    s.add_argument("--ids", required=True, help="run-local JSON array of exact track/arc/via UUIDs")
    s.add_argument("--board-sha256", required=True, help="current work PCB SHA-256")
    s.set_defaults(fn=_handler(cmd_lock))

    s = ps.add_parser("connectivity", help="physical copper components, islands and track-end joints per net")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    _fills(s, what="fill state for pad/via flashing and zone fills")
    s.add_argument("--without-zone-fills", action="store_true", help="leave zone fills out on purpose")
    s.add_argument("--nets", type=_names, metavar="A,B", help="nets analysed (default: every net)")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_connectivity))

    s = ps.add_parser("path", help="routed length from chosen pads to their first contact, trunk, vias and stubs",
                      description="Shortest copper path along track centrelines per source pad, optionally against a "
                                  "base geometry. Zone copper has no length. Diagnostic only: no ranking or limits.")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    s.add_argument("--spec", required=True, help="kai.pcb-path/1 JSON inside the run")
    s.add_argument("--base", metavar="GEOMETRY", help="earlier geometry to compare with, pads matched by UUID")
    _fills(s, what="fill state read from every geometry")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_path))

    s = ps.add_parser("coverage", help="trace coverage by a declared reference layer, and reference joints at vias",
                      description="Plan-view geometry, not return current. The spec names every reference layer; "
                                  "there is no default layer map.")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    s.add_argument("--spec", required=True, help="kai.pcb-coverage/1 JSON inside the run")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_coverage))

    s = ps.add_parser("assembly", help="declared plugs, probes, height limits and power loops, and missing 3D models",
                      description="Checks the run profile's `assembly` section against placed parts, board edge and "
                                  "holes. A missing height or envelope makes the result incomplete, never clear. "
                                  "Also lists overlapping holes and measures paste on the listed exposed pads.")
    _board(s)
    s.add_argument("--geometry", required=True, help=geometry_help + " of --board")
    _fills(s)
    s.add_argument("--all-models", action="store_true",
                   help="also list the footprints whose 3D models are found (model_inventory); models lists only the "
                        "exceptions")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_assembly))

    s = ps.add_parser("lands", help="holes, paste, mask webs and declared terminals against solderable pad copper",
                      description="Measures from the openings KiCad plots: hole to solderable land, hole to paste, "
                                  "mask web, and the share of a terminal (profile assembly.terminals) on its land. "
                                  "Each value names its limiting pair. Numbers only, no verdict.")
    _board(s)
    s.add_argument("--geometry", required=True, help=geometry_help + " of --board")
    _fills(s)
    s.add_argument("--refs", type=_names, metavar="J1,U2", help="pads of these footprints (default: every pad)")
    s.add_argument("--pads", type=_names, metavar="J1.MP,UUID", help="these pads, by REF.NUMBER or UUID")
    s.add_argument("--below", type=_limit, action="append", default=[], metavar="MEASURE=VALUE",
                   help="also list values below this limit: hole_to_land, hole_to_paste, mask_web (mm) or terminal "
                        "(percent); repeatable")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_lands))

    s = ps.add_parser("nc-copper", help="tracks, vias, fills and joined tabs on no-connect nets or without a net",
                      description="Lists each connected piece of such copper with UUIDs, layers, lengths and pads, for "
                                  "review. It authorises no removal and says nothing about solder strength.")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    _fills(s)
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_nc_copper))

    s = ps.add_parser("bends", help="corners, reversals, fold-backs and overlaps of changed tracks")
    _run(s)
    _two(s)
    s.add_argument("--style", choices=["profile", "none"], default="profile",
                   help="also list the run profile style's violations on changed tracks (default profile)")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_bends))

    s = ps.add_parser("geodesic", help="ground geodesic distances on a raster (legacy models, diagnostic)",
                      description="Model, resolution, window, net, layers, fills and transition cost come from the "
                                  "query file (pcb_geodesic). Not an electrical return-current simulation.")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    s.add_argument("--queries", required=True, help="query JSON inside the run")
    s.add_argument("--paths", action="store_true", help="also return target-to-source paths")
    s.add_argument("--backend", choices=["python", "native"], default="python",
                   help="solver backend: python (default) or native, the MSVC x64 kernel registered in "
                        "tools/pcb-native/kernels.json (setup.ps1 builds and registers it); refused when none verifies")
    s.add_argument("--max-cells", type=_count, help="raster cell limit over all layers (default 5000000)")
    s.add_argument("--max-bytes", type=_count, help="estimated memory limit in bytes (default 512 MiB)")
    _timeout(s, 120)
    s.set_defaults(fn=_handler(cmd_geodesic))

    s = ps.add_parser("proximity", help="gaps and exposure of added and changed copper to declared net groups")
    _run(s)
    _two(s)
    s.add_argument("--groups", required=True, help='JSON {"groups": [{"name", "nets", "layers", "exposure_mm"}]}')
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_proximity))

    s = ps.add_parser("crossings", help="raw track-pair crossing events in both layer directions")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    s.add_argument("--groups", required=True, help='JSON {"groups": [{"name", "nets"}], "layers", "exclude_nets"}')
    s.add_argument("--grouping", help="JSON grouping/counting policy (none: raw events only)")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_crossings))

    s = ps.add_parser("rails", help="reference rails beside sensitive lines at crossing sites")
    _run(s)
    s.add_argument("--geometry", required=True, help=geometry_help)
    s.add_argument("--crossings", required=True, help="kai pcb crossings result of this same geometry")
    s.add_argument("--spec", required=True, help="rail spec JSON (fills, method, layers, reference_nets, ...)")
    _timeout(s, 300)
    s.set_defaults(fn=_handler(cmd_rails))

    s = ps.add_parser("build", help="apply a validated kai.pcb-delta/1 to scratch/edit/<label> and check it",
                      description="Validates the whole delta against the bound board hashes, prepares (or with "
                                  "--continue continues) scratch/edit/<label>/, applies it with KiCad, verifies "
                                  "exactly the requested changes and runs kai edit's check. work/ is never "
                                  "changed: apply after the user's approval with `kai edit <run> <label> --apply "
                                  "--reason ...`.")
    s.add_argument("run")
    s.add_argument("label", help="edit label (as kai edit)")
    s.add_argument("--spec", required=True, metavar="DELTA.json", help="kai.pcb-delta/1 file inside the run; its operations and an example: "
                        "skills/kicad-verify-route/references/pcb-edits.md")
    s.add_argument("--continue", dest="continue_edit", action="store_true",
                   help="apply to the existing unapplied copy (the delta binds that copy's hashes)")
    s.add_argument("--strict", action="store_true",
                   help="check the built copy as `kai edit --check --strict` does, instead of checking it again")
    s.add_argument("--timeout", type=_number, default=600, help="seconds per KiCad process (default 600)")
    s.set_defaults(fn=_handler(cmd_build))

    s = ps.add_parser("sync", help="sync schematic netlist to scratch/edit/<label> by KIID_PATH",
                      description="Exports a fresh schematic netlist (primary kicadsexpr for escaped PCB net names, "
                                  "pin/sheet metadata, component classes and variants; auxiliary kicadxml for "
                                  "exclude_from_board), resolves footprint libraries via fp-lib-table, checks "
                                  "preflight safety blockers (missing/ambiguous KIID_PATH, missing libraries, "
                                  "deferred footprint replacement, routed-pad net splits, Net-Tie conflicts), and "
                                  "stages minimal delta changes into scratch/edit/<label>/. Idempotent when already "
                                  "in sync; work/ is never changed directly.")
    s.add_argument("run")
    s.add_argument("label", help="edit label (as kai edit)")
    s.add_argument("--dry-run", action="store_true", help="plan and check preflight blockers without writing")
    s.add_argument("--continue", dest="continue_edit", action="store_true",
                   help="sync against the existing unapplied edit copy instead of work/")
    s.add_argument("--allow-alias-fpid", action="store_true",
                   help="allow in-place FPID rebind only when the resolved target .kicad_mod is proven "
                        "placed-equivalent to the board footprint (same pads/geometry/drills/mask/paste/zones/courtyard; "
                        "unlocked; preserves all UUIDs and copper)")
    s.add_argument("--timeout", type=_number, default=600, help="seconds per KiCad process (default 600)")
    s.set_defaults(fn=_handler(cmd_sync))

    s = ps.add_parser("relink", help="preview, then repair footprints that lost their schematic link (KIID_PATH)",
                      description="Without --apply, lists every footprint without a KIID_PATH whose reference names one "
                                  "schematic instance with the same value, FPID, pin numbers and pad nets and no "
                                  "conflicting procurement field or sheet, the change it would get, every rejected "
                                  "footprint with the reason and the new parts it may be, and the plan digest. With "
                                  "--apply, computes the plan again, refuses another digest and writes only path, "
                                  "sheetname and sheetfile to "
                                  "scratch/edit/<label>/. work/ stays as it is, except that KiCad may write its local "
                                  "state <project>.kicad_prl there.")
    s.add_argument("run")
    s.add_argument("label", help="edit label (as kai edit)")
    s.add_argument("--continue", dest="continue_edit", action="store_true",
                   help="use the existing unapplied edit copy instead of work/")
    s.add_argument("--apply", metavar="PLAN_SHA256", help="repair the copy with exactly the previewed plan")
    s.add_argument("--timeout", type=_number, default=600, help="seconds per KiCad process (default 600)")
    s.set_defaults(fn=_handler(cmd_relink))

    s = ps.add_parser("script", help="run a supervised pcbnew script on an existing unapplied edit copy and check it",
                      description="CLI-only: copies FILE into scratch/pcb/script-<id>/, runs edit(board, pcbnew, kai) "
                                  "under KiCad Python on a temporary copy of scratch/edit/<label>/ with headless "
                                  "assert suppression and Job Object timeout, saves with skip_settings=True, "
                                  "atomically updates the edit copy, records a receipt and runs `kai edit --check`. "
                                  "Use kai.via_width/kai.delete_item/kai.item_uuid instead of zero-arg GetWidth() "
                                  "or board.Remove().")
    s.add_argument("run")
    s.add_argument("label", help="existing unapplied edit label (prepared with `kai edit --prepare`)")
    s.add_argument("--script", required=True, metavar="FILE", help="Python file defining edit(board, pcbnew, kai)")
    _timeout(s, core.DEFAULT_CMD_TIMEOUT_S)
    s.set_defaults(fn=_handler(cmd_script))
    return p
