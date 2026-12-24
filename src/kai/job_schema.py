"""Closed CLI request schemas and validation."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from jsonschema import Draft202012Validator

from . import core

SCHEMA = "kai.job-request/1"
BOUND_SCHEMA = "kai.job-request/2"
TERMINAL = frozenset(("completed", "failed", "cancelled", "timed_out", "interrupted"))


class JobRequest(TypedDict):
    schema: str
    request_id: str
    operation: str
    parameters: dict[str, Any]
    run_id: NotRequired[str]
    timeout_seconds: NotRequired[float]
    expected_inputs: NotRequired[dict[str, str | None]]


class Artifact(TypedDict):
    kind: str
    path: str


class JobResult(TypedDict):
    schema: str
    run_id: str
    job_id: str
    state: str
    exit_code: int | None
    error: str | None
    command_output: Any
    stdout_path: str
    stderr_path: str
    artifacts: list[Artifact]


IDENTIFIER = {"type": "string", "pattern": r"^\w(?:[\w.-]*[\w-])?$",
              "maxLength": 160}
JOB_ID = {"type": "string", "pattern": "^[a-f0-9]{32}$"}
TEXT = {"type": "string", "minLength": 1, "maxLength": 4096}
BOOL = {"type": "boolean", "default": False}
TARGET = {"type": "string", "enum": ["work", "original"], "default": "work"}
NUMBER = {"type": "number"}
POSITIVE = {"type": "number", "exclusiveMinimum": 0}
NAMES = {"type": "array", "items": TEXT, "minItems": 1, "maxItems": 10000, "uniqueItems": True}
FILE_FIELDS = {"geometry", "base", "new", "base_report", "new_report", "spec", "queries",
               "groups", "grouping", "crossings", "overlay", "highlight", "onto", "jobs", "intent"}


def obj(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def enum(*values):
    return {"type": "string", "enum": list(values)}


SELECTOR = {"oneOf": [
    obj({"kind": enum("work", "original")}, ["kind"]),
    obj({"kind": enum("edit", "candidate", "scratch"), "ref": TEXT}, ["kind", "ref"]),
]}
FILTERS = {"window": {"type": "array", "items": NUMBER, "minItems": 4, "maxItems": 4},
           **{key: NAMES for key in ("layers", "nets", "exclude_nets", "refs")},
           "kinds": {"type": "array", "minItems": 1, "uniqueItems": True, "items": enum(
               "footprints", "pads", "non_copper_pads", "tracks", "vias", "zones", "copper_graphics")}}
RENDER_FILTERS = {**FILTERS, "kinds": {"type": "array", "minItems": 1, "uniqueItems": True, "items": enum(
    "footprints", "pads", "non_copper_pads", "tracks", "vias", "zones", "copper_graphics", "outline")}}
TWO = {"base": TEXT, "new": TEXT, "base_fills": enum("saved", "refilled"),
       "new_fills": enum("saved", "refilled")}
FILL = {"fills": enum("saved", "refilled")}
PARAMETERS = {
    "run.start": obj({"source": TEXT, "name": IDENTIFIER, "new": BOOL, "with_3d": BOOL,
                      "successor_of": IDENTIFIER, "reason": TEXT}, ["source"]),
    "run.status": obj({}),
    "check.erc": obj({"target": TARGET, "refresh": BOOL, "strict": BOOL,
                      "limit": {"type": "integer", "minimum": 1, "maximum": 10000}}),
    "check.drc": obj({"target": TARGET, "refresh": BOOL,
                      "limit": {"type": "integer", "minimum": 1, "maximum": 10000}}),
    "check.netlist": obj({"target": TARGET, "refresh": BOOL}),
    "check.libcheck": obj({"erc": BOOL}),
    "check.final": obj({}),
    "pcb.dump": obj({"board": SELECTOR, "fills": enum("saved", "refill", "both"),
                     "tolerance": POSITIVE}),
    "pcb.query": obj({"geometry": TEXT, **FILTERS, **FILL}, ["geometry"]),
    "pcb.render": obj({"geometry": TEXT, **RENDER_FILTERS, **FILL, "px_per_mm": POSITIVE,
                       "formats": {"type": "array", "items": enum("svg", "png"),
                                   "minItems": 1, "uniqueItems": True},
                       "highlight_refs": NAMES, "highlight": TEXT, "overlay": TEXT}, ["geometry"]),
    "pcb.diff": obj({**TWO, "nets": NAMES, "detail": NAMES}, TWO),
    "pcb.drc-diff": obj({"base_report": TEXT, "new_report": TEXT}, ["base_report", "new_report"]),
    "pcb.delta": obj({"base": TEXT, "new": TEXT}, ["base", "new"]),
    "pcb.rebase": obj({"spec": TEXT, "onto": TEXT}, ["spec", "onto"]),
    "pcb.connectivity": obj({"geometry": TEXT, **FILL, "without_zone_fills": BOOL, "nets": NAMES},
                            ["geometry", "fills"]),
    "pcb.path": obj({"geometry": TEXT, "spec": TEXT, "base": TEXT, **FILL}, ["geometry", "spec", "fills"]),
    "pcb.bends": obj(TWO, TWO),
    "pcb.geodesic": obj({"geometry": TEXT, "queries": TEXT, "paths": BOOL,
                         "backend": enum("python", "native"),
                         "max_cells": {"type": "integer", "minimum": 1, "maximum": 5000000},
                         "max_bytes": {"type": "integer", "minimum": 1, "maximum": 536870912}},
                        ["geometry", "queries"]),
    "pcb.proximity": obj({**TWO, "groups": TEXT}, [*TWO, "groups"]),
    "pcb.crossings": obj({"geometry": TEXT, "groups": TEXT, "grouping": TEXT}, ["geometry", "groups"]),
    "pcb.rails": obj({"geometry": TEXT, "crossings": TEXT, "spec": TEXT},
                     ["geometry", "crossings", "spec"]),
    "stage.prepare": obj({"label": IDENTIFIER}, ["label"]),
    "stage.place": obj({"label": IDENTIFIER, "continue_edit": BOOL, "placements": {
        "type": "array", "minItems": 1, "maxItems": 10000, "items": obj({
            "ref": TEXT, "x_mm": NUMBER, "y_mm": NUMBER, "rotation_deg": NUMBER,
            "side": enum("F", "B")}, ["ref", "x_mm", "y_mm", "rotation_deg", "side"])}},
        ["label", "placements"]),
    "stage.build": obj({"label": IDENTIFIER, "spec": TEXT}, ["label", "spec"]),
    "stage.sync": obj({"label": IDENTIFIER, "dry_run": BOOL, "continue_edit": BOOL, "allow_alias_fpid": BOOL},
                      ["label"]),
    "stage.route": obj({"label": IDENTIFIER, "engine": enum("freerouting", "grid"),
                        "board": {"oneOf": [
                            obj({"kind": enum("work")}, ["kind"]),
                            obj({"kind": enum("edit"), "ref": TEXT}, ["kind", "ref"])]},
                        "jobs": TEXT,
                        "connect": {"type": "array", "minItems": 1, "maxItems": 100,
                                    "items": {"type": "array", "items": TEXT, "minItems": 2, "maxItems": 2}},
                        "intent": TEXT,
                        "margin": POSITIVE,
                        "pitch": POSITIVE,
                        "layers": NAMES,
                        "via": {"type": "integer", "minimum": 0, "maximum": 100},
                        "width": POSITIVE,
                        "nets": NAMES, "exclude": NAMES,
                        "passes": {"type": "integer", "minimum": 1, "maximum": 1000},
                        "threads": {"type": "integer", "minimum": 0, "maximum": 64},
                        "angle": {"type": "integer", "enum": [45, 90]},
                        "no_fanout": BOOL}, ["label"]),
    "stage.fillet": obj({"label": IDENTIFIER, "radius": POSITIVE, "min_radius": POSITIVE}, ["label"]),
}

PARAMETERS["run.start"]["allOf"] = [
    {"if": {"anyOf": [{"required": ["successor_of"]}, {"required": ["reason"]}]},
     "then": {"required": ["successor_of", "reason", "new"], "properties": {"new": {"const": True}}}}]
PARAMETERS["stage.route"]["allOf"] = [
    {"if": {"properties": {"engine": {"const": "grid"}}, "required": ["engine"]},
     "then": {"oneOf": [{"required": ["jobs"]}, {"required": ["connect"]}, {"required": ["intent"]}],
              "not": {"anyOf": [{"required": [name]} for name in
                               ("nets", "exclude", "passes", "threads", "angle", "no_fanout")]}},
     "else": {"not": {"anyOf": [{"required": [name]} for name in
                                ("jobs", "connect", "intent", "margin", "pitch", "layers", "via", "width")]}}},
    {"if": {"required": ["jobs"]},
     "then": {"not": {"anyOf": [{"required": [name]} for name in
                                ("margin", "pitch", "layers", "via", "width")]}}},
]


_HASH = {"type": "string", "pattern": "^[a-f0-9]{64}$", "maxLength": 64}
_INPUTS = {
    **{key: _HASH for key in ("work_tree_sha256", "policy_sha256", "parameters_sha256", "files_sha256")},
    **{key: {"type": ["string", "null"], "pattern": _HASH["pattern"], "maxLength": 64}
       for key in ("board", "project", "rules", "edit_tree_sha256", "edit_marker_sha256")},
}


def request_schema(operations=None):
    variants = []
    for operation in operations or PARAMETERS:
        props = {"schema": {"const": SCHEMA}, "request_id": JOB_ID,
                 "operation": {"const": operation}, "parameters": PARAMETERS[operation],
                 "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 3600}}
        required = ["schema", "request_id", "operation", "parameters"]
        if operation != "run.start":
            props["run_id"] = IDENTIFIER
            required.append("run_id")
        variants.append(obj(props, required))
        if operation.startswith("stage."):
            variants.append(obj({**props, "schema": {"const": BOUND_SCHEMA},
                                 "expected_inputs": obj(_INPUTS, _INPUTS)}, [*required, "expected_inputs"]))
    return {"type": "object", "oneOf": variants}


RESULT_SCHEMA = obj({
    "schema": {"const": "kai.job-result/1"}, "run_id": IDENTIFIER, "job_id": JOB_ID,
    "state": enum(*sorted(TERMINAL)), "exit_code": {"type": ["integer", "null"]},
    "error": {"type": ["string", "null"]}, "command_output": {},
    "stdout_path": TEXT, "stderr_path": TEXT,
    "artifacts": {"type": "array", "items": obj({"kind": TEXT, "path": TEXT}, ["kind", "path"])},
}, JobResult.__required_keys__)


def plain_id(value, *, job=False):
    from .edit import WIN_DEVICE_RE
    schema = JOB_ID if job else IDENTIFIER
    if not isinstance(value, str) or not re.fullmatch(schema["pattern"], value) or len(value) > 160:
        raise ValueError("expected a safe exact job/run identifier")
    if core.path_hazard(value) or WIN_DEVICE_RE.fullmatch(value):
        raise ValueError("unsafe job/run identifier")
    return value


def relative_path(value):
    if not isinstance(value, str) or not value or "\0" in value or core.path_hazard(value):
        raise ValueError("expected a safe run-relative artifact path")
    parts = re.split(r"[\\/]", value)
    if Path(value).is_absolute() or any(p in ("", ".", "..") or ":" in p for p in parts):
        raise ValueError("expected a safe run-relative artifact path")
    return Path(*parts)


def validate_result(result):
    error = next(Draft202012Validator(RESULT_SCHEMA).iter_errors(result), None)
    if error:
        raise ValueError(f"invalid job result: {error.message}")
    plain_id(result["run_id"])
    plain_id(result["job_id"], job=True)
    for value in [result["stdout_path"], result["stderr_path"],
                  *(item["path"] for item in result["artifacts"])]:
        relative_path(value)
    return result


def validate_request(request):
    try:
        request = json.loads(json.dumps(request, allow_nan=False, ensure_ascii=False).encode("utf-8"))
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise ValueError("request must contain finite JSON values") from exc
    operation = request.get("operation") if isinstance(request, dict) else None
    if not isinstance(operation, str) or operation not in PARAMETERS:
        raise ValueError("invalid typed job request: unknown operation")
    schema = request_schema([operation])
    error = next(Draft202012Validator(schema).iter_errors(request), None)
    if error:
        detail = next((e for e in error.context if e.validator != "const"), error)
        raise ValueError(f"invalid typed job request: {detail.json_path}: {detail.message[:500]}")
    operation, p = request["operation"], request["parameters"]
    for field, schema in PARAMETERS[operation]["properties"].items():
        if field in p and "default" in schema and p[field] == schema["default"]:
            del p[field]
    if "run_id" in request:
        plain_id(request["run_id"])
    for field in ("label", "name", "successor_of"):
        if field in p:
            plain_id(p[field])
            if field == "label" and not core.LABEL_RE.fullmatch(p[field]):
                raise ValueError("invalid edit/output label")
    if operation != "run.start":
        for field in FILE_FIELDS & p.keys():
            p[field] = relative_path(p[field]).as_posix()
    for field in ("nets", "exclude", "exclude_nets", "layers", "refs", "kinds", "detail",
                  "highlight_refs"):
        if field in p and any("," in item or "\0" in item for item in p[field]):
            raise ValueError(f"{field}: names cannot contain comma or NUL")
    selector = p.get("board")
    if selector and "ref" in selector:
        if selector["kind"] == "scratch":
            rel = relative_path(selector["ref"])
            if rel.parts[0] != "scratch":
                raise ValueError("scratch selector must start with scratch/")
            selector["ref"] = rel.as_posix()
        else:
            plain_id(selector["ref"])
    if operation == "run.start":
        source = p["source"]
        if "\0" in source or core.path_hazard(source) or not Path(source).is_absolute():
            raise ValueError("run source must be an absolute safe local path")
        if not core.inside_unlinked(Path(source), Path(Path(source).anchor)):
            raise ValueError("run source must not traverse a link or junction")
        p["source"] = str(Path(source).resolve())
    if "window" in p:
        from .dispatch import validate_window
        validate_window(p["window"])
    if operation == "stage.fillet":
        from .dispatch import validate_fillet_radii
        validate_fillet_radii(p.get("radius"), p.get("min_radius", 0.05))
    if operation == "stage.place":
        refs = [item["ref"] for item in p["placements"]]
        if len(set(refs)) != len(refs):
            raise ValueError("duplicate placement reference")
    request.setdefault("timeout_seconds", 1800 if operation == "stage.route" else 600)
    return request


def start_namespace(request):
    from argparse import Namespace
    p = request["parameters"]
    return Namespace(project=p["source"], name=p.get("name"), profile=None,
                     new=p.get("new", False), with_3d=p.get("with_3d", False),
                     successor_of=p.get("successor_of"), reason=p.get("reason"))
