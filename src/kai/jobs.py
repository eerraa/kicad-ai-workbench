"""Typed job catalog, request loading and CLI registration."""
from __future__ import annotations

import json
import sys
from pathlib import Path

MAX_REQUEST_BYTES = 16 * 1024 * 1024


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key[:80]!r}")
        result[key] = value
    return result


def load_document(source: str, use):
    """use(the document) for a single bounded UTF-8 JSON document from a file or, for "-", stdin."""
    from . import core
    if source == "-":
        if sys.stdin is None:
            raise ValueError("stdin is unavailable")
        data = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_REQUEST_BYTES + 1)
        if isinstance(data, str):
            data = data.encode("utf-8")
    else:
        if reason := core.path_hazard(source):
            raise ValueError(f"unsafe request path: {reason}")
        path = Path(source).absolute()
        if not core.inside_unlinked(path, Path(path.anchor)) or core.entry_problem(path):
            raise ValueError("request must be a local regular file without links")
        with path.open("rb") as stream:
            data = stream.read(MAX_REQUEST_BYTES + 1)
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError(f"request exceeds {MAX_REQUEST_BYTES} bytes")
    try:
        return use(json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_object))
    except (OverflowError, RecursionError) as exc:
        raise ValueError("JSON request exceeds numeric or nesting limits") from exc


def _load_request(source: str) -> dict:
    """Read a request identically for submit and validate."""
    from .job_schema import validate_request
    return load_document(source, validate_request)


def _example(name: str) -> dict:
    from . import core, job_schema
    examples = {
        "source": str(core.WORKBENCH / "examples" / "two-resistor" / "two_resistor.kicad_pro"),
        "label": "demo-edit", "fills": "refilled", "base_fills": "refilled", "new_fills": "refilled",
        "placements": [{"ref": "R1", "x_mm": 10, "y_mm": 15, "rotation_deg": 90, "side": "F"}],
    }
    params = {field: examples.get(field, f"scratch/{field}.json")
              for field in job_schema.PARAMETERS[name]["required"]}
    request = {"schema": job_schema.SCHEMA, "request_id": "a" * 32, "operation": name, "parameters": params}
    if name != "run.start":
        request["run_id"] = "demo"
    return request


def catalog(operation=None) -> dict:
    from . import dispatch, job_schema
    if dispatch.ACTIONS.keys() != job_schema.PARAMETERS.keys():
        raise ValueError("job action registry and request schema disagree")

    def describe(spec):
        versions = [job_schema.SCHEMA]
        if spec.effect == "copy":
            versions.append(job_schema.BOUND_SCHEMA)
        return {"operation": spec.operation, "effect": spec.effect, "run_kind": spec.run_kind,
                "request_versions": versions}

    info = {"schema": "kai.job-catalog/1", "max_request_bytes": MAX_REQUEST_BYTES}
    if operation is None:
        return {**info, "operations": [describe(spec) for spec in dispatch.ACTIONS.values()]}
    if operation not in dispatch.ACTIONS:
        raise ValueError("unknown or unsupported job operation")
    return {**info, **describe(dispatch.ACTIONS[operation]),
            "request_schema": job_schema.request_schema([operation]),
            "example": _example(operation)}


def status(run_id: str, job_id: str) -> dict:
    from .job_runtime import status as inspect
    return inspect(run_id, job_id)


def list_jobs(run_id: str) -> dict:
    from .job_runtime import list_jobs as inspect
    return inspect(run_id)


def cancel(run_id: str, job_id: str) -> dict:
    from .job_runtime import cancel as request_cancel
    return request_cancel(run_id, job_id)


def _print(call, *args) -> int:
    from .core import print_json
    try:
        result = call(*args)
    except (ValueError, OSError) as exc:
        print_json({"error": str(exc)})
        return 2
    print_json(result)
    return 0


def cmd_job_schema(a) -> int:
    return _print(catalog, a.operation)


def cmd_job_validate(a) -> int:
    from . import job_runtime
    return _print(lambda: job_runtime.inspect_request(_load_request(a.request)))


def cmd_job_submit(a) -> int:
    from . import job_runtime
    return _print(lambda: job_runtime.submit(_load_request(a.request)))


def cmd_job_status(a) -> int:
    return _print(status, a.run_id, a.job_id)


def cmd_job_list(a) -> int:
    return _print(list_jobs, a.run_id)


def cmd_job_cancel(a) -> int:
    return _print(cancel, a.run_id, a.job_id)


def add_parser(sub):
    """Register with kai's subparsers. run_id intentionally bypasses cli.main's run dispatch."""
    parser = sub.add_parser("job", help="submit, inspect and cancel durable typed kai jobs")
    commands = parser.add_subparsers(dest="job_cmd", required=True)
    schema = commands.add_parser("schema", help="list restricted jobs or inspect one schema and example")
    schema.add_argument("operation", nargs="?")
    schema.set_defaults(fn=cmd_job_schema)
    for name, handler, purpose in (
            ("validate", cmd_job_validate, "inspect without submitting, reserving or creating a run"),
            ("submit", cmd_job_submit, "submit a durable job")):
        child = commands.add_parser(name, help=purpose)
        child.add_argument("--request", required=True, help="UTF-8 JSON file or - for stdin (16 MiB max)")
        child.set_defaults(fn=handler)
    for name, handler in (("status", cmd_job_status), ("cancel", cmd_job_cancel),
                          ("list", cmd_job_list)):
        child = commands.add_parser(name)
        child.add_argument("run_id")
        if name != "list":
            child.add_argument("job_id")
        child.set_defaults(fn=handler)
    return parser
