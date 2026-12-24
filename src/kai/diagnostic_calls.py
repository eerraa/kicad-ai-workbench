"""Redacted auxiliary call history. Scope is one run."""
from __future__ import annotations

from collections import Counter, deque
import math

CAPACITY = 200
_MESSAGES = {
    "timeout": "time budget exceeded",
    "handler_reported": "diagnostic reported a failure",
    "validation": "request refused",
    "not_found": "requested file not found",
    "incomplete": "verification incomplete",
    "internal": "diagnostic unavailable",
}


def exception_kind(exc):
    """Use the same fixed error classes on both sides of the worker boundary."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, FileNotFoundError):
        return "not_found"
    if isinstance(exc, ValueError):
        return "validation"
    return "internal"


def record(name, started, duration, error=None, *, coverage=None):
    """Never retain arguments, host paths, component names or exception text."""
    row = {"tool_name": name, "started_at": started, "duration_ms": round(duration * 1000, 3),
           "status": "error" if error else "ok", "error_kind": error, "error_message": _MESSAGES.get(error)}
    if coverage:
        row["coverage"] = coverage
    return row


def pcb_records(result, started):
    duration = result["elapsed_s"]
    payload = result["data"] or result["partial"] or {}
    if "calls" not in result["parameters"]:
        error = None if result["ok"] else ("timeout" if result["completeness"] == "timed_out" else "incomplete")
        return [record("route_net_auto", started, duration, error)]
    rows = []
    for name in result["parameters"]["calls"]:
        coverage = payload["summary"][name]["coverage"]
        timing = payload.get("timings", {}).get(name)
        error = None
        if coverage == "failed":
            reported = payload["summary"][name].get("error_kind")
            if reported in _MESSAGES:
                error = reported
            elif result["completeness"] == "timed_out":
                error = "timeout"
            elif name in payload.get("raw", {}):
                error = "handler_reported"
            else:
                error = "internal"
        rows.append(record(name, *(timing or (started, duration)), error,
                           coverage="incomplete" if coverage == "incomplete" else None))
        if not timing:
            rows[-1]["timing_scope"] = "command"
    return rows


class History:
    def __init__(self):
        self._rows = deque(maxlen=CAPACITY)
        self._tools, self._errors = Counter(), Counter()

    def add(self, row):
        self._rows.append(row)
        self._tools[row["tool_name"]] += 1
        if row["error_kind"]:
            self._errors[row["error_kind"]] += 1

    def query(self, limit=20, tool_name=None, status=None):
        if ((limit is not None and type(limit) is not int) or status not in (None, "ok", "error")
                or (tool_name is not None and not isinstance(tool_name, str))):
            raise ValueError("invalid recent-call filters")
        calls = [r.copy() for r in reversed(self._rows) if (not status or r["status"] == status)
                 and (tool_name is None or r["tool_name"] == tool_name)]
        count, failed = self._tools.total(), self._errors.total()
        stats = {"total_calls": count, "total_errors": failed, "calls_by_tool": dict(self._tools),
                 "errors_by_kind": dict(self._errors), "error_rate": failed / count if count else 0.0,
                 "buffer_capacity": CAPACITY, "buffer_size": len(self._rows)}
        return {"success": True, "calls": calls[:limit], "stats": stats}


def cmd_calls(run, args):
    from . import core
    from .run import read_journal
    if args.limit is not None and not 1 <= args.limit <= CAPACITY:
        core.die(f"expected limit 1..{CAPACITY}")
    history = History()
    known = ("board_summary", "board_inspect", "get_unrouted_nets", "measure_clearance",
             "detect_mistakes", "list_mistake_categories", "evaluate_placement", "placement_analyze",
             "placement_suggestions", "screenshot_board", "screenshot_schematic", "route_net_auto")
    for event in read_journal(run.path):
        if not isinstance(event, dict) or event.get("event") not in ("pcb-analysis", "review-images"):
            continue
        rows = event.get("calls")
        if not isinstance(rows, list):
            continue
        for item in rows:
            if not isinstance(item, dict) or item.get("tool_name") not in known:
                continue
            start, ms, error = item.get("started_at"), item.get("duration_ms"), item.get("error_kind")
            if not all(type(t) in (int, float) and 0 <= t < 1e15 and math.isfinite(t) for t in (start, ms)):
                continue
            if error is not None and (not isinstance(error, str) or error not in _MESSAGES):
                continue
            row = record(item["tool_name"], start, ms / 1000, error)
            if item.get("status") != row["status"]:
                continue
            if item.get("coverage") == "incomplete":
                row["coverage"] = "incomplete"
            if item.get("timing_scope") == "command":
                row["timing_scope"] = "command"
            history.add(row)
    try:
        data = history.query(20 if args.limit is None else args.limit, args.tool_name, args.call_status)
    except ValueError as exc:
        core.die(str(exc))
    core.print_json({"schema": "kai.calls/1", "scope": "run", "run_id": run.path.name, **data})
    return 0
