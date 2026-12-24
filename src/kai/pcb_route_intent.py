"""Intent-based local grid routing compiler (`--connect` / `--intent` -> `kai.route-jobs/1`).

Compiles high-level pad/item connection intents into an inspectable, hash-bound, policy-bound
`kai.route-jobs/1` JSON file written under `<run>/scratch/pcb/route-intent-<id>/jobs.json`, which
then feeds directly into the existing `pcb_route.prepare()` and `routing._cmd_route_grid()` pipeline.
All critical-net, off-board, sensitive-crossing, ground-return, and strict acceptance gates stay
unchanged.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
from typing import Any
import uuid

from . import core, pcb_build, pcb_io, route_source
from .pcb_contract import ContractError
from .pcb_route_native import check_grid_effort, effort_budgets
from .pcb_route_spec import (
    JOBS_SCHEMA,
    _endpoint as validate_route_endpoint,
    effective_policy,
    policy_sha256,
    validate_jobs,
    whole_nm,
)
from .profiles import run_profile, run_style
from .run import Run

INTENT_SCHEMA = "kai.route-intent/1"
DEFAULT_MARGIN_MM = 5.0
DEFAULT_PITCH_MM = 0.05
DEFAULT_VIA_MAX = 2
_MAX_VIA_SPAN_LAYERS = 4
_SAFE_LABEL_CLEAN = re.compile(r"[^A-Za-z0-9_-]+")


def _strict_load_json(path: Path, field: str = "/intent") -> Any:
    def unique(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ContractError(field, f"duplicate JSON key {k!r}")
            out[k] = v
        return out

    def constant(name):
        raise ContractError(field, f"non-finite JSON number {name}")

    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique, parse_constant=constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError(field, f"invalid JSON: {exc}") from None


def _is_full_uuid(text: str) -> bool:
    try:
        return str(uuid.UUID(text)) == text.lower()
    except (ValueError, AttributeError):
        return False


def parse_endpoint_spec(spec: Any, path: str) -> dict[str, Any]:
    """Parse `'REF.PAD'`, exact hyphenated UUID, or a `kai.route-jobs/1` endpoint object."""
    if isinstance(spec, dict):
        return dict(validate_route_endpoint(spec, path))
    if not isinstance(spec, str) or not spec.strip():
        raise ContractError(path, "expected 'REF.PAD' or exact item UUID")
    text = spec.strip()
    if _is_full_uuid(text):
        return {"item": text.lower()}
    ref, sep, number = text.partition(".")
    if not sep or not ref or not number or "." in number:
        raise ContractError(path, f"expected 'REF.PAD' or exact hyphenated UUID, got {spec!r}")
    return {"pad": {"ref": ref, "number": number}}


def _check_positive(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ContractError(path, "expected finite positive number")
    return float(value)


def _check_via_value(value: Any, path: str) -> int | dict[str, Any] | None:
    if value is None:
        return 0
    if isinstance(value, dict):
        return value
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ContractError(path, "expected non-negative integer max vias (0 disables vias) or via object")
    return value


def _check_layers_list(value: Any, path: str) -> list[str]:
    if not isinstance(value, list) or not value or any(not isinstance(x, str) or not x for x in value):
        raise ContractError(path, "expected non-empty array of copper layer names")
    if len(set(value)) != len(value):
        raise ContractError(path, "duplicate layer name")
    return list(value)


def load_intent(path: Path) -> dict[str, Any]:
    """Load and structurally validate a `kai.route-intent/1` JSON file."""
    data = _strict_load_json(path, "/intent")
    if not isinstance(data, dict):
        raise ContractError("/intent", "expected JSON object")
    allowed_top = {"schema", "connections", "defaults", "sensitive"}
    extra = sorted(set(data) - allowed_top)
    if extra:
        raise ContractError("/intent", f"unknown field(s): {extra}")
    if data.get("schema") != INTENT_SCHEMA:
        raise ContractError("/intent/schema", f"expected {INTENT_SCHEMA!r}")
    conns = data.get("connections")
    if not isinstance(conns, list) or not conns:
        raise ContractError("/intent/connections", "expected non-empty array of connections")
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ContractError("/intent/defaults", "expected object")
    allowed_defaults = {"margin", "pitch", "layers", "via", "width"}
    if extra_def := sorted(set(defaults) - allowed_defaults):
        raise ContractError("/intent/defaults", f"unknown default field(s): {extra_def}")
    if "margin" in defaults:
        _check_positive(defaults["margin"], "/intent/defaults/margin")
    if "pitch" in defaults:
        _check_positive(defaults["pitch"], "/intent/defaults/pitch")
    if "layers" in defaults:
        _check_layers_list(defaults["layers"], "/intent/defaults/layers")
    if "via" in defaults:
        _check_via_value(defaults["via"], "/intent/defaults/via")
    if "width" in defaults:
        _check_positive(defaults["width"], "/intent/defaults/width")

    allowed_conn = {"id", "start", "goal", "margin", "pitch", "layers", "via", "width", "remove", "keepouts", "costs"}
    for i, conn in enumerate(conns):
        p = f"/intent/connections/{i}"
        if not isinstance(conn, dict):
            raise ContractError(p, "expected connection object")
        if extra_c := sorted(set(conn) - allowed_conn):
            raise ContractError(p, f"unknown connection field(s): {extra_c}")
        if "start" not in conn or "goal" not in conn:
            raise ContractError(p, "connection requires 'start' and 'goal'")
        parse_endpoint_spec(conn["start"], f"{p}/start")
        parse_endpoint_spec(conn["goal"], f"{p}/goal")
        if "margin" in conn:
            _check_positive(conn["margin"], f"{p}/margin")
        if "pitch" in conn:
            _check_positive(conn["pitch"], f"{p}/pitch")
        if "layers" in conn:
            _check_layers_list(conn["layers"], f"{p}/layers")
        if "via" in conn:
            _check_via_value(conn["via"], f"{p}/via")
        if "width" in conn:
            _check_positive(conn["width"], f"{p}/width")
    return data


def _resolve_item(geometry: dict[str, Any], items: dict[str, tuple[str, dict[str, Any]]],
                  end: dict[str, Any], path: str) -> tuple[str, dict[str, Any]]:
    if "pad" in end:
        ref, number = end["pad"]["ref"], end["pad"]["number"]
        try:
            uid = pcb_build.resolve_id(geometry, ref, number)
        except ContractError as exc:
            raise ContractError(path, f"{ref}.{number}: {exc.reason} (use exact pad UUID when ambiguous)") from None
    else:
        uid = end["item"]
    found = items.get(uid.lower())
    if found is None or found[0] not in ("pads", "tracks", "vias"):
        raise ContractError(path, f"endpoint {uid!r} is not an existing copper pad, track or via on the board")
    return found


def _item_layers(kind: str, item: dict[str, Any]) -> list[str]:
    if kind == "tracks":
        return [item["layer"]]
    return [layer for layer in item.get("layers", []) if (item.get("copper") or {}).get(layer)]


def _item_bbox(kind: str, item: dict[str, Any]) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    if kind == "tracks":
        pts = [item["start"], item["end"]] + ([item["mid"]] if item.get("mid") else [])
        half = float(item.get("width", 0.0)) / 2.0
        for x, y in pts:
            xs.extend((x - half, x + half))
            ys.extend((y - half, y + half))
    else:
        pos = item.get("pos")
        if pos:
            xs.append(float(pos[0]))
            ys.append(float(pos[1]))
        for polys in (item.get("copper") or {}).values():
            for poly in polys:
                for x, y in poly.get("outer", []):
                    xs.append(float(x))
                    ys.append(float(y))
    return (min(xs), min(ys), max(xs), max(ys))


def _outline_bbox(geometry: dict[str, Any]) -> tuple[float, float, float, float] | None:
    xs: list[float] = []
    ys: list[float] = []
    for poly in geometry.get("outline", []):
        for x, y in poly.get("outer", []):
            xs.append(float(x))
            ys.append(float(y))
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _snap_down_um(val: float) -> float:
    return math.floor(val * 1000.0) / 1000.0


def _snap_up_um(val: float) -> float:
    return math.ceil(val * 1000.0) / 1000.0


def _grid_cells(region: list[float], pitch: float, n_layers: int) -> int:
    nx = int(math.floor((region[2] - region[0]) / pitch + 1e-9)) + 1
    ny = int(math.floor((region[3] - region[1]) / pitch + 1e-9)) + 1
    return nx * ny * n_layers


def _choose_layers(requested: list[str] | None, board_layers: list[str],
                   start_layers: list[str], goal_layers: list[str],
                   vias_enabled: bool, path: str) -> list[str]:
    if requested is not None:
        unknown = [layer for layer in requested if layer not in board_layers]
        if unknown:
            raise ContractError(path, f"layer(s) not enabled on this board: {unknown}")
        ordered = [layer for layer in board_layers if layer in set(requested)]
    else:
        if len(board_layers) <= _MAX_VIA_SPAN_LAYERS or not vias_enabled:
            ordered = list(board_layers)
        else:
            needed = set(start_layers) | set(goal_layers) | {board_layers[0], board_layers[-1]}
            ordered = [layer for layer in board_layers if layer in needed]
            if len(ordered) > _MAX_VIA_SPAN_LAYERS:
                raise ContractError(
                    path,
                    f"board has {len(board_layers)} copper layers and endpoints span {len(ordered)} layers; "
                    f"specify at most {_MAX_VIA_SPAN_LAYERS} layers with --layers",
                )
    if vias_enabled and len(ordered) > _MAX_VIA_SPAN_LAYERS:
        raise ContractError(
            path,
            f"at most {_MAX_VIA_SPAN_LAYERS} layers allowed when vias are enabled (got {len(ordered)}); "
            "pass fewer layers with --layers or disable vias with --via 0",
        )
    if not (set(start_layers) & set(ordered)):
        raise ContractError(path, f"start endpoint has no copper on routing layers {ordered}")
    if not (set(goal_layers) & set(ordered)):
        raise ContractError(path, f"goal endpoint has no copper on routing layers {ordered}")
    return ordered


def _job_id(explicit: str | None, idx: int, start_raw: Any, goal_raw: Any, seen: set[str]) -> str:
    if explicit is not None:
        if not isinstance(explicit, str) or not core.LABEL_RE.fullmatch(explicit):
            raise ContractError(f"/jobs/{idx}/id", f"invalid job id {explicit!r}")
        if explicit in seen:
            raise ContractError(f"/jobs/{idx}/id", f"duplicate job id {explicit!r}")
        seen.add(explicit)
        return explicit
    def short(raw):
        if isinstance(raw, str):
            return _SAFE_LABEL_CLEAN.sub("-", raw).strip("-")[:18] or "end"
        if isinstance(raw, dict) and "pad" in raw:
            return _SAFE_LABEL_CLEAN.sub("-", f"{raw['pad']['ref']}-{raw['pad']['number']}").strip("-")[:18]
        return "item"
    base = f"c{idx + 1:02d}-{short(start_raw)}-to-{short(goal_raw)}"[:48].rstrip("-.")
    if not core.LABEL_RE.fullmatch(base):
        base = f"conn-{idx + 1:02d}"
    cand = base
    suffix = 2
    while cand in seen:
        cand = f"{base}-{suffix}"
        suffix += 1
    seen.add(cand)
    return cand


def compile_intent(
    run: Run,
    *,
    selector: str = "work",
    connects: list[tuple[str, str]] | None = None,
    intent_path: Path | None = None,
    margin: float | None = None,
    pitch: float | None = None,
    layers: list[str] | None = None,
    via_max: int | None = None,
    width: float | None = None,
    timeout: float = 600.0,
    grid_effort: int = 1,
) -> tuple[Path, dict[str, Any]]:
    """Compile `--connect` pairs or a `kai.route-intent/1` file into `<run>/scratch/pcb/route-intent-<id>/jobs.json`."""
    grid_effort = check_grid_effort(grid_effort)
    if bool(connects) == (intent_path is not None):
        raise ContractError("/intent", "provide either --connect pairs or --intent FILE (not both)")
    if margin is not None:
        _check_positive(margin, "/margin")
    if pitch is not None:
        _check_positive(pitch, "/pitch")
        if not whole_nm(pitch) or not (0.001 <= pitch <= 10.0):
            raise ContractError("/pitch", "pitch must be whole nanometres in [0.001, 10] mm")
    if layers is not None:
        _check_layers_list(layers, "/layers")
    if via_max is not None:
        _check_via_value(via_max, "/via")
    if width is not None:
        _check_positive(width, "/width")

    defaults: dict[str, Any] = {}
    sensitive: list[dict[str, Any]] = []
    if intent_path is not None:
        loaded = load_intent(intent_path)
        defaults = dict(loaded.get("defaults") or {})
        sensitive = list(loaded.get("sensitive") or [])
        raw_conns = list(loaded["connections"])
    else:
        raw_conns = [{"start": pair[0], "goal": pair[1]} for pair in (connects or [])]

    _, board, _revision = route_source.select(run, selector)
    hashes = pcb_io.input_hashes(run, board)
    effective = effective_policy(run_profile(run), run_style(run))
    pol_sha = policy_sha256(effective)

    temp = pcb_io.allocate_temp(run, "pcb-route-intent")
    try:
        _, _, geometry = pcb_build.extract_source(run, board, hashes, temp, timeout, fills="saved")
    finally:
        if os.path.lexists(temp):
            try:
                core.remove_tree(temp, run.path)
            except Exception:
                pass

    board_layers = list(geometry["layers"])
    outline_box = _outline_bbox(geometry)
    items = {
        item["id"].lower(): (kind, item)
        for kind in ("pads", "tracks", "vias")
        for item in geometry.get(kind, [])
    }
    max_cells = effort_budgets(grid_effort).max_cells
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for i, conn in enumerate(raw_conns):
        p = f"/connections/{i}"
        start_spec = parse_endpoint_spec(conn["start"], f"{p}/start")
        goal_spec = parse_endpoint_spec(conn["goal"], f"{p}/goal")
        start_kind, start_item = _resolve_item(geometry, items, start_spec, f"{p}/start")
        goal_kind, goal_item = _resolve_item(geometry, items, goal_spec, f"{p}/goal")
        if start_item["id"].lower() == goal_item["id"].lower():
            raise ContractError(f"{p}/goal", "start and goal resolve to the same board item")
        start_net, goal_net = start_item.get("net") or "", goal_item.get("net") or ""
        if not start_net or not goal_net:
            raise ContractError(p, f"endpoints must belong to a named net (got start={start_net!r}, goal={goal_net!r})")
        if start_net != goal_net:
            raise ContractError(p, f"start and goal are on different nets: {start_net!r} vs {goal_net!r}")

        eff_margin = float(margin if margin is not None else conn.get("margin", defaults.get("margin", DEFAULT_MARGIN_MM)))
        eff_pitch = float(pitch if pitch is not None else conn.get("pitch", defaults.get("pitch", DEFAULT_PITCH_MM)))
        if not whole_nm(eff_pitch) or not (0.001 <= eff_pitch <= 10.0):
            raise ContractError(f"{p}/pitch", "pitch must be whole nanometres in [0.001, 10] mm")

        eff_via_cfg = via_max if via_max is not None else conn.get("via", defaults.get("via", DEFAULT_VIA_MAX))
        vias_enabled = (eff_via_cfg is not None) and (eff_via_cfg != 0)
        req_layers = layers if layers is not None else conn.get("layers", defaults.get("layers"))
        start_layers = _item_layers(start_kind, start_item)
        goal_layers = _item_layers(goal_kind, goal_item)
        job_layers = _choose_layers(req_layers, board_layers, start_layers, goal_layers, vias_enabled, f"{p}/layers")

        if isinstance(eff_via_cfg, dict):
            job_via: dict[str, Any] | None = dict(eff_via_cfg)
        elif not vias_enabled or len(job_layers) < 2:
            job_via = None
        else:
            job_via = {"layers": [job_layers[0], job_layers[-1]], "max": int(eff_via_cfg)}

        sx0, sy0, sx1, sy1 = _item_bbox(start_kind, start_item)
        gx0, gy0, gx1, gy1 = _item_bbox(goal_kind, goal_item)
        raw_x0, raw_y0 = min(sx0, gx0) - eff_margin, min(sy0, gy0) - eff_margin
        raw_x1, raw_y1 = max(sx1, gx1) + eff_margin, max(sy1, gy1) + eff_margin
        if outline_box is not None:
            bx0, by0, bx1, by1 = outline_box
            # Clamp to board outline, but never clip past the endpoints' own copper bounding box.
            raw_x0 = max(raw_x0, min(bx0, sx0, gx0))
            raw_y0 = max(raw_y0, min(by0, sy0, gy0))
            raw_x1 = min(raw_x1, max(bx1, sx1, gx1))
            raw_y1 = min(raw_y1, max(by1, sy1, gy1))
        x0, y0 = _snap_down_um(raw_x0), _snap_down_um(raw_y0)
        x1, y1 = _snap_up_um(raw_x1), _snap_up_um(raw_y1)
        if x1 <= x0:
            x1 = round(x0 + eff_pitch, 6)
        if y1 <= y0:
            y1 = round(y0 + eff_pitch, 6)
        region = [x0, y0, x1, y1]
        cells = _grid_cells(region, eff_pitch, len(job_layers))
        if cells > max_cells:
            raise ContractError(
                f"{p}/grid",
                f"compiled local grid needs {cells} cells (budget {max_cells}); "
                "reduce --margin, increase --pitch, or limit --layers",
            )

        start_out = {"item": start_item["id"], **({"exit": start_spec["exit"]} if "exit" in start_spec else {})}
        goal_out = {"item": goal_item["id"], **({"exit": goal_spec["exit"]} if "exit" in goal_spec else {})}
        job: dict[str, Any] = {
            "id": _job_id(conn.get("id"), i, conn["start"], conn["goal"], seen_ids),
            "net": start_net,
            "start": start_out,
            "goal": goal_out,
            "region": region,
            "grid": {"pitch": eff_pitch, "origin": [x0, y0]},
            "layers": job_layers,
            "via": job_via,
        }
        eff_width = width if width is not None else conn.get("width", defaults.get("width"))
        if eff_width is not None:
            job["width"] = float(eff_width)
        for opt in ("remove", "keepouts", "costs"):
            if opt in conn:
                job[opt] = conn[opt]
        jobs.append(job)

    doc: dict[str, Any] = {
        "schema": JOBS_SCHEMA,
        "units": "mm",
        "input_hashes": hashes,
        "policy_sha256": pol_sha,
        "jobs": jobs,
    }
    if sensitive:
        doc["sensitive"] = sensitive
    validate_jobs(doc)

    out_dir = pcb_io.allocate_output(run, "route-intent")
    jobs_path = pcb_io.fresh_scratch_file(run, (out_dir / "jobs.json").relative_to(run.path).as_posix())
    core.write_json(jobs_path, doc)
    return jobs_path, doc
