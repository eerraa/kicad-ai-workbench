"""Shared typed dispatch registry aligning CLI handlers and supervised jobs.

Both direct CLI commands and durable jobs (`job_runtime._execute`) invoke the same trusted
kailib handlers with typed Python arguments instead of round-tripping through argv strings
and argparse re-parsing.
"""
from __future__ import annotations

from argparse import Namespace
from dataclasses import dataclass
import math
from pathlib import Path
import sys
from typing import Any, Callable

from .core import die
from .pcb_contract import ContractError
from .run import Run


def validate_window(values: Any) -> list[float]:
    """Validate [x0, y0, x1, y1] mm with finite numbers and x0 < x1, y0 < y1."""
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        raise ValueError("expected [x0, y0, x1, y1] in mm with x0 < x1 and y0 < y1")
    out: list[float] = []
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item):
            raise ValueError(f"window coordinates must be finite numbers, got {item!r}")
        out.append(float(item))
    if not (out[0] < out[2] and out[1] < out[3]):
        raise ValueError(f"window requires x0 < x1 and y0 < y1, got {out!r}")
    return out


def validate_fillet_radii(radius: float | None, min_radius: float | None) -> None:
    """Validate optional fillet radii consistently across CLI and job schemas."""
    if radius is not None:
        if isinstance(radius, bool) or not isinstance(radius, (int, float)) or not math.isfinite(radius) or radius <= 0:
            raise ValueError(f"radius must be a finite number > 0, got {radius!r}")
    if min_radius is not None:
        if (isinstance(min_radius, bool) or not isinstance(min_radius, (int, float))
                or not math.isfinite(min_radius) or min_radius <= 0):
            raise ValueError(f"min_radius must be a finite number > 0, got {min_radius!r}")
    if radius is not None and min_radius is not None and min_radius > radius:
        raise ValueError(f"need 0 < min_radius ({min_radius:g}) <= radius ({radius:g})")


def validate_run_kind(run: Run, required_kind: str, command_name: str, *, use_die: bool = False) -> None:
    """Enforce project vs library run kind once across CLI, preflight, and worker dispatch."""
    if required_kind in ("any", "none"):
        return
    if required_kind == "project" and run.kind != "project":
        from . import library
        msg = (f"{command_name} needs a KiCad project; {run.path.name} is a library run. "
               f"{library.LIBRARY_FLOW}")
        if use_die:
            die(msg)
        raise ValueError("operation requires a project run")
    if required_kind == "library" and run.kind != "library":
        msg = f"{command_name} checks library runs; {run.path.name} is a project run (use erc/drc/final)"
        if use_die:
            die(msg)
        raise ValueError("libcheck requires a library run")


def run_pcb_handler(fn: Callable[[Namespace, Run], int], args: Namespace, run: Run) -> int:
    """Run a pcb subcommand with the single canonical ContractError / BuildError exit mapping."""
    try:
        return fn(args, run)
    except ContractError as exc:
        from .pcb_build import BuildError
        if isinstance(exc, BuildError):
            for note in getattr(exc, "__notes__", ()):  # why verify_changes refused the edit (pcb_build_diag)
                print(note, file=sys.stderr)
            die(f"pcb {args.pcb_cmd}: {exc} (the edit copy was left as it was)", 1)
        die(f"pcb {args.pcb_cmd} refused: {exc}")


def _selector_string(selector: dict | str | None, default: str = "work") -> str:
    if selector is None:
        return default
    if isinstance(selector, str):
        return selector
    return selector["kind"] if "ref" not in selector else f"{selector['kind']}:{selector['ref']}"


@dataclass(frozen=True)
class ActionSpec:
    operation: str
    run_kind: str  # "none" | "any" | "project" | "library"
    needs_lock: bool
    accepts_timeout: bool
    build_args: Callable[[dict[str, Any], Path | None, float | None], Namespace]
    invoke: Callable[[Run | None, Namespace, dict | None], int]

    @property
    def effect(self) -> str:
        """Maximum effect on the design run. All submissions also write job records."""
        if self.operation == "run.start":
            return "lifecycle"
        if self.operation == "run.status":
            return "read"
        if self.operation.startswith("stage."):
            return "copy"
        if self.operation.startswith(("check.", "pcb.")):
            return "report"
        raise ValueError(f"missing job effect: {self.operation}")


def _invoke_start(_run: Run | None, ns: Namespace, reservation: dict | None) -> int:
    from . import lifecycle
    if reservation is None:
        raise ValueError("run.start job dispatch requires a start reservation")
    return lifecycle.start_into_reservation(ns, reservation)


def _invoke_status(run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from . import library, report
    assert run is not None
    if run.kind == "library":
        return library.cmd_status(ns)
    return report.cmd_status(ns)


def _invoke_erc(_run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from .schematic import cmd_erc
    return cmd_erc(ns)


def _invoke_drc(_run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from .board import cmd_drc
    return cmd_drc(ns)


def _invoke_netlist(_run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from .schematic import cmd_netlist
    return cmd_netlist(ns)


def _invoke_libcheck(_run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from . import library
    return library.cmd_libcheck(ns)


def _invoke_final(run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from . import library, report
    assert run is not None
    return (library if run.kind == "library" else report).cmd_final(ns)


def _pcb_invoker(name: str) -> Callable[[Run | None, Namespace, dict | None], int]:
    def _call(run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
        from . import pcb
        assert run is not None
        fn = getattr(pcb, f"cmd_{name.replace('-', '_')}")
        return run_pcb_handler(fn, ns, run)
    return _call


def _invoke_edit(_run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from .edit import cmd_edit
    return cmd_edit(ns)


def _invoke_place(_run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from .edit import cmd_place
    return cmd_place(ns)


def _invoke_route(_run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from .routing import cmd_route
    return cmd_route(ns)


def _invoke_fillet(_run: Run | None, ns: Namespace, _reservation: dict | None) -> int:
    from .fillet import cmd_fillet
    return cmd_fillet(ns)


def _run_str(run_dir: Path | None) -> str:
    if run_dir is None:
        raise ValueError("operation requires a bound run directory")
    return str(run_dir)


def _pcb_base(name: str, p: dict[str, Any], run_dir: Path | None, timeout: float | None,
              default_timeout: float) -> dict[str, Any]:
    return {
        "run": _run_str(run_dir),
        "pcb_cmd": name,
        "label": p.get("label"),
        "timeout": default_timeout if timeout is None else float(timeout),
    }


def _build_start(p: dict[str, Any], _run_dir: Path | None, _timeout: float | None) -> Namespace:
    return Namespace(project=p["source"], name=p.get("name"), profile=None,
                     new=bool(p.get("new", False)), with_3d=bool(p.get("with_3d", False)),
                     successor_of=p.get("successor_of"), reason=p.get("reason"))


def _build_status(_p: dict[str, Any], run_dir: Path | None, _timeout: float | None) -> Namespace:
    return Namespace(run=_run_str(run_dir))


def _build_erc(p: dict[str, Any], run_dir: Path | None, _timeout: float | None) -> Namespace:
    return Namespace(run=_run_str(run_dir), target=p.get("target", "work"),
                     force=bool(p.get("refresh", False)), strict=bool(p.get("strict", False)),
                     limit=int(p.get("limit", 40)))


def _build_drc(p: dict[str, Any], run_dir: Path | None, _timeout: float | None) -> Namespace:
    return Namespace(run=_run_str(run_dir), target=p.get("target", "work"),
                     force=bool(p.get("refresh", False)), limit=int(p.get("limit", 40)))


def _build_netlist(p: dict[str, Any], run_dir: Path | None, _timeout: float | None) -> Namespace:
    return Namespace(run=_run_str(run_dir), target=p.get("target", "work"),
                     force=bool(p.get("refresh", False)))


def _build_libcheck(p: dict[str, Any], run_dir: Path | None, _timeout: float | None) -> Namespace:
    return Namespace(run=_run_str(run_dir), project=[], erc=bool(p.get("erc", False)))


def _build_pcb_dump(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("dump", p, run_dir, timeout, 600.0),
        board=_selector_string(p.get("board"), "work"),
        fills=p.get("fills", "saved"),
        tolerance=float(p.get("tolerance", 0.005)),
        simulate_remove=None,
    )


def _build_pcb_query(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("query", p, run_dir, timeout, 300.0),
        geometry=p["geometry"],
        fills=p.get("fills"),
        window=validate_window(p["window"]) if "window" in p else None,
        layers=list(p["layers"]) if "layers" in p else None,
        nets=list(p["nets"]) if "nets" in p else None,
        exclude_nets=list(p["exclude_nets"]) if "exclude_nets" in p else None,
        refs=list(p["refs"]) if "refs" in p else None,
        kinds=list(p["kinds"]) if "kinds" in p else None,
    )


def _build_pcb_render(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("render", p, run_dir, timeout, 300.0),
        geometry=p["geometry"],
        fills=p.get("fills"),
        window=validate_window(p["window"]) if "window" in p else None,
        layers=list(p["layers"]) if "layers" in p else None,
        nets=list(p["nets"]) if "nets" in p else None,
        exclude_nets=list(p["exclude_nets"]) if "exclude_nets" in p else None,
        refs=list(p["refs"]) if "refs" in p else None,
        kinds=list(p["kinds"]) if "kinds" in p else None,
        px_per_mm=float(p.get("px_per_mm", 20.0)),
        formats=list(p.get("formats", ["svg", "png"])),
        highlight_refs=list(p["highlight_refs"]) if "highlight_refs" in p else None,
        highlight=p.get("highlight"),
        overlay=p.get("overlay"),
    )


def _build_pcb_diff(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("diff", p, run_dir, timeout, 300.0),
        base=p["base"], new=p["new"],
        base_fills=p["base_fills"], new_fills=p["new_fills"],
        nets=list(p["nets"]) if "nets" in p else None,
        detail=list(p["detail"]) if "detail" in p else None,
    )


def _build_pcb_drc_diff(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("drc-diff", p, run_dir, timeout, 300.0),
        base_report=p["base_report"], new_report=p["new_report"],
    )


def _build_pcb_delta(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(**_pcb_base("delta", p, run_dir, timeout, 300.0), base=p["base"], new=p["new"])


def _build_pcb_rebase(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(**_pcb_base("rebase", p, run_dir, timeout, 300.0), spec=p["spec"], onto=p["onto"])


def _build_pcb_connectivity(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("connectivity", p, run_dir, timeout, 300.0),
        geometry=p["geometry"], fills=p["fills"],
        without_zone_fills=bool(p.get("without_zone_fills", False)),
        nets=list(p["nets"]) if "nets" in p else None,
    )


def _build_pcb_path(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("path", p, run_dir, timeout, 300.0),
        geometry=p["geometry"], spec=p["spec"], base=p.get("base"), fills=p["fills"],
    )


def _build_pcb_bends(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("bends", p, run_dir, timeout, 300.0),
        base=p["base"], new=p["new"],
        base_fills=p["base_fills"], new_fills=p["new_fills"],
        style="profile",
    )


def _build_pcb_geodesic(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("geodesic", p, run_dir, timeout, 120.0),
        geometry=p["geometry"], queries=p["queries"],
        paths=bool(p.get("paths", False)),
        backend=p.get("backend", "python"),
        max_cells=p.get("max_cells"), max_bytes=p.get("max_bytes"),
    )


def _build_pcb_proximity(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("proximity", p, run_dir, timeout, 300.0),
        base=p["base"], new=p["new"],
        base_fills=p["base_fills"], new_fills=p["new_fills"],
        groups=p["groups"],
    )


def _build_pcb_crossings(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("crossings", p, run_dir, timeout, 300.0),
        geometry=p["geometry"], groups=p["groups"], grouping=p.get("grouping"),
    )


def _build_pcb_rails(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        **_pcb_base("rails", p, run_dir, timeout, 300.0),
        geometry=p["geometry"], crossings=p["crossings"], spec=p["spec"],
    )


def _build_stage_prepare(p: dict[str, Any], run_dir: Path | None, _timeout: float | None) -> Namespace:
    return Namespace(
        run=_run_str(run_dir), label=p["label"],
        prepare=True, check=False, apply=False,
        force=False, reason=None, strict=False, allow_open=[],
    )


def _build_stage_place(p: dict[str, Any], run_dir: Path | None, _timeout: float | None) -> Namespace:
    return Namespace(run=_run_str(run_dir), label=p["label"], spec=p["spec"], force=False,
                     continue_edit=bool(p.get("continue_edit", False)))


def _build_stage_build(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        run=_run_str(run_dir), pcb_cmd="build", label=p["label"],
        spec=p["spec"], continue_edit=False, strict=False,
        timeout=600.0 if timeout is None else float(timeout),
    )


def _build_stage_sync(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    return Namespace(
        run=_run_str(run_dir), pcb_cmd="sync", label=p["label"],
        dry_run=bool(p.get("dry_run", False)),
        continue_edit=bool(p.get("continue_edit", False)),
        allow_alias_fpid=bool(p.get("allow_alias_fpid", False)),
        timeout=600.0 if timeout is None else float(timeout),
    )


def _build_stage_route(p: dict[str, Any], run_dir: Path | None, timeout: float | None) -> Namespace:
    route_timeout = 1800 if timeout is None else int(timeout)
    return Namespace(
        run=_run_str(run_dir),
        engine=p.get("engine", "freerouting"),
        label=p["label"],
        board=_selector_string(p.get("board"), "work"),
        jobs=p.get("jobs"),
        connect=[list(pair) for pair in p["connect"]] if "connect" in p else None,
        intent=p.get("intent"),
        margin=float(p["margin"]) if "margin" in p else None,
        pitch=float(p["pitch"]) if "pitch" in p else None,
        layers=list(p["layers"]) if "layers" in p else None,
        via=int(p["via"]) if "via" in p else None,
        width=float(p["width"]) if "width" in p else None,
        nets=list(p["nets"]) if "nets" in p else None,
        exclude=list(p["exclude"]) if "exclude" in p else None,
        passes=int(p.get("passes", 100)),
        threads=int(p.get("threads", 0)),
        timeout=route_timeout,
        angle=p.get("angle"),
        allow_critical=False,
        allow_offboard=False,
        no_fanout=bool(p.get("no_fanout", False)),
        grid_effort=None,
    )


def _build_stage_fillet(p: dict[str, Any], run_dir: Path | None, _timeout: float | None) -> Namespace:
    min_radius = float(p.get("min_radius", 0.05))
    validate_fillet_radii(p.get("radius"), min_radius)
    return Namespace(
        run=_run_str(run_dir), label=p["label"],
        radius=p.get("radius"), min_radius=min_radius,
        force=False,
    )


ACTIONS: dict[str, ActionSpec] = {
    "run.start": ActionSpec("run.start", "none", False, False, _build_start, _invoke_start),
    "run.status": ActionSpec("run.status", "any", False, False, _build_status, _invoke_status),
    "check.erc": ActionSpec("check.erc", "project", True, False, _build_erc, _invoke_erc),
    "check.drc": ActionSpec("check.drc", "project", True, False, _build_drc, _invoke_drc),
    "check.netlist": ActionSpec("check.netlist", "project", True, False, _build_netlist, _invoke_netlist),
    "check.libcheck": ActionSpec("check.libcheck", "library", True, False, _build_libcheck, _invoke_libcheck),
    "check.final": ActionSpec("check.final", "any", True, False, _build_status, _invoke_final),
    "pcb.dump": ActionSpec("pcb.dump", "project", True, True, _build_pcb_dump, _pcb_invoker("dump")),
    "pcb.query": ActionSpec("pcb.query", "project", True, True, _build_pcb_query, _pcb_invoker("query")),
    "pcb.render": ActionSpec("pcb.render", "project", True, True, _build_pcb_render, _pcb_invoker("render")),
    "pcb.diff": ActionSpec("pcb.diff", "project", True, True, _build_pcb_diff, _pcb_invoker("diff")),
    "pcb.drc-diff": ActionSpec("pcb.drc-diff", "project", True, True, _build_pcb_drc_diff, _pcb_invoker("drc-diff")),
    "pcb.delta": ActionSpec("pcb.delta", "project", True, True, _build_pcb_delta, _pcb_invoker("delta")),
    "pcb.rebase": ActionSpec("pcb.rebase", "project", True, True, _build_pcb_rebase, _pcb_invoker("rebase")),
    "pcb.connectivity": ActionSpec("pcb.connectivity", "project", True, True, _build_pcb_connectivity,
                                   _pcb_invoker("connectivity")),
    "pcb.path": ActionSpec("pcb.path", "project", True, True, _build_pcb_path, _pcb_invoker("path")),
    "pcb.bends": ActionSpec("pcb.bends", "project", True, True, _build_pcb_bends, _pcb_invoker("bends")),
    "pcb.geodesic": ActionSpec("pcb.geodesic", "project", True, True, _build_pcb_geodesic, _pcb_invoker("geodesic")),
    "pcb.proximity": ActionSpec("pcb.proximity", "project", True, True, _build_pcb_proximity,
                                _pcb_invoker("proximity")),
    "pcb.crossings": ActionSpec("pcb.crossings", "project", True, True, _build_pcb_crossings,
                                _pcb_invoker("crossings")),
    "pcb.rails": ActionSpec("pcb.rails", "project", True, True, _build_pcb_rails, _pcb_invoker("rails")),
    "stage.prepare": ActionSpec("stage.prepare", "project", True, False, _build_stage_prepare, _invoke_edit),
    "stage.place": ActionSpec("stage.place", "project", True, False, _build_stage_place, _invoke_place),
    "stage.build": ActionSpec("stage.build", "project", True, True, _build_stage_build, _pcb_invoker("build")),
    "stage.sync": ActionSpec("stage.sync", "project", True, True, _build_stage_sync, _pcb_invoker("sync")),
    "stage.route": ActionSpec("stage.route", "project", True, True, _build_stage_route, _invoke_route),
    "stage.fillet": ActionSpec("stage.fillet", "project", True, False, _build_stage_fillet, _invoke_fillet),
}


def execute_request(prepared_request: dict[str, Any], *, run_dir: Path | None = None,
                    timeout: float | None = None, reservation: dict | None = None) -> int:
    """Invoke the trusted internal handler for a validated, preflighted job request."""
    operation = prepared_request["operation"]
    spec = ACTIONS.get(operation)
    if spec is None:
        raise ValueError(f"unsupported typed dispatch operation: {operation!r}")
    run = None
    if spec.run_kind != "none":
        if run_dir is None:
            raise ValueError(f"{operation} requires a bound run directory")
        run = Run(Path(run_dir))
        validate_run_kind(run, spec.run_kind, operation)
    ns = spec.build_args(prepared_request["parameters"], run_dir, timeout if spec.accepts_timeout else None)
    return spec.invoke(run, ns, reservation)
