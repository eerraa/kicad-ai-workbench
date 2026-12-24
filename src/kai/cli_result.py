"""`kai --json <command>`: one versioned JSON envelope on stdout instead of the command's own output.

The envelope reports what ran and which files hold the evidence. It never grants design approval. The same strict
JSON conversion gives jobs their command_output when a handler's stdout is not one JSON value.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
from pathlib import Path
import sys
import traceback
from typing import NamedTuple

from . import core


SCHEMA = "kai.cli-result/1"


class Output(NamedTuple):
    kind: str           # what the result is about; only ADOPTABLE kinds can carry an adoption state
    form: str           # human stdout: json (one value), mixed (a value and text), text, raw (another program's text)
    reports: tuple = ()  # result keys that name files, or path templates (with a "/") over arguments and result
    rule: str | None = None  # job_assessment.classify operation; without one coverage is not_evaluated


ADOPTABLE = {"edit", "candidate"}
RELAYS_EXIT = {"passthrough", "export", "review"}  # kinds that can return the exit code of the program they ran
_CANDIDATE = "candidates/{id}/candidate.json"
_ANALYSES = ("placement analyze", "placement suggest", "inspect", "mistakes", "clearance", "route-experiment", "dump",
             "query", "render", "diff", "drc-diff", "delta", "rebase", "scope", "connectivity", "bends", "geodesic",
             "proximity", "crossings", "rails", "assign", "assign-check", "path", "coverage", "assembly",
             "nc-copper", "lands")

# Every leaf command, and every mode of a command that requires one: tests/test_cli_result.py walks the parser.
COMMANDS = {
    ("init",): Output("lifecycle", "json"),
    ("start",): Output("lifecycle", "json"),
    ("profile",): Output("lifecycle", "json"),
    ("close",): Output("lifecycle", "json"),
    ("libcheck",): Output("check", "json", ("report", "summary"), "check.libcheck"),
    ("erc",): Output("check", "json", ("report",), "check.erc"),
    ("drc",): Output("check", "json", ("report",), "check.drc"),
    ("netlist",): Output("check", "json", ("parsed",), "check.netlist"),
    ("facts",): Output("report", "json", ("facts", "reports/metrics-{target}.json")),
    ("context",): Output("report", "text", ("reports/review-context-{target}.md",)),
    ("pins",): Output("report", "json"),
    ("datasheets",): Output("report", "json"),
    ("happy",): Output("report", "json", ("summary_file",)),
    ("review", "plan"): Output("review", "json", ("path",)),
    ("review", "images"): Output("review", "json", ("manifest",)),
    ("review", "gallery"): Output("review", "json", ("page", "manifest")),
    ("review", "gallery-index"): Output("review", "json", ("page", "manifest")),
    ("review-merge",): Output("review", "json", ("reports/deep-review-summary.json",)),
    ("diff",): Output("report", "text", ("result",)),
    ("verify-source",): Output("report", "json"),
    ("advisory",): Output("report", "json", ("report",)),
    ("evidence",): Output("report", "json"),
    ("disposition",): Output("report", "json", ("file",)),
    ("impact",): Output("report", "json"),
    ("classify",): Output("report", "json", ("written", "existing")),
    ("gate",): Output("gate", "json"),
    ("route",): Output("candidate", "json", (_CANDIDATE,), "stage.route"),
    ("refine",): Output("candidate", "json", (_CANDIDATE,)),
    ("reevaluate",): Output("candidate", "json", (_CANDIDATE,)),
    ("compare",): Output("report", "text", ("report",)),
    ("inefficiency",): Output("report", "json", ("reports/inefficiency.json",)),
    ("optimize",): Output("work-change", "json", ("candidates/{candidate}/decision.json",)),
    ("accept",): Output("work-change", "json"),
    ("rollback",): Output("work-change", "json"),
    ("bench-prep",): Output("work-change", "json"),
    ("edit", "--prepare"): Output("edit", "json", (), "stage.prepare"),
    ("edit", "--check"): Output("edit", "text", ("edit_report",), "stage.check"),
    ("edit", "--apply"): Output("work-change", "mixed", ("reports/edit-{label}.json",)),
    ("place",): Output("edit", "text", ("edit_report",), "stage.place"),
    ("fillet",): Output("edit", "text", ("edit_report",), "stage.fillet"),
    ("pcb", "lock"): Output("edit", "mixed", (), "stage.prepare"),
    ("pcb", "build"): Output("edit", "mixed", ("result", "edit_report"), "stage.build"),
    ("pcb", "sync"): Output("edit", "mixed", ("result", "edit_report"), "stage.sync"),
    ("pcb", "relink"): Output("edit", "mixed", ("result", "edit_report"), "stage.sync"),
    ("pcb", "script"): Output("edit", "mixed", ("receipt", "edit_report"), "stage.script"),
    **{("pcb", *name.split()): Output("analysis", "json", ("result", "geometry", "listing_file", "files"),
                                      "pcb." + name.replace(" ", ".")) for name in _ANALYSES},
    ("cli",): Output("passthrough", "raw"),
    ("pdftotext",): Output("passthrough", "raw"),
    ("export",): Output("export", "json", ("{export}/manifest.json",)),
    **{("job", name): Output("job", "json") for name in ("schema", "validate", "submit", "status", "cancel", "list")},
    ("source-apply",): Output("publication", "json", ("record",)),
    ("rules", "refresh"): Output("publication", "json", ("record_path",)),
    ("final",): Output("verdict", "json", ("reports/final.json",), "check.final"),
    ("report",): Output("report", "text", ("report",)),
    ("status",): Output("status", "json"),
    ("list",): Output("status", "json"),
    ("doctor",): Output("status", "json"),
    ("campaign",): Output("status", "json"),
    **{("integrate", name): Output("integration", "json") for name in ("status", "install", "uninstall")},
}


def json_safe(value, notes: list, pointer: str = ""):
    """Copy of `value` with NaN and Infinity as null; `notes` gets one line for each."""
    if isinstance(value, float) and not math.isfinite(value):
        notes.append(f"non-finite number {value} at {pointer or '/'} reported as null")
        return None
    if isinstance(value, dict):
        return {k: json_safe(v, notes, pointer + "/" + str(k).replace("~", "~0").replace("/", "~1"))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v, notes, f"{pointer}/{i}") for i, v in enumerate(value)]
    return value


def wanted(argv) -> bool:
    """Whether --json stands before the command; argparse may still refuse the arguments."""
    value = False
    for token in argv:
        if len(token) > 2 and "--json".startswith(token):
            return True  # argparse never takes a flag as the value of --wait-lock
        if value:
            value = False
        elif not token.startswith("-"):
            return False
        else:
            value = len(token) > 2 and "--wait-lock".startswith(token)
    return False


def command_of(parser, a) -> tuple:
    """Key of the parsed command in COMMANDS."""
    path = ()
    while sub := next((x for x in parser._actions if isinstance(x, argparse._SubParsersAction)), None):
        name = getattr(a, sub.dest)
        path, parser = (*path, name), sub.choices[name]
    return path + tuple(x.option_strings[0] for group in parser._mutually_exclusive_groups if group.required
                        for x in group._group_actions if getattr(a, x.dest))


class _Result:
    """The command's structured value, read together with its reports while the handler still holds the run lock."""

    def __init__(self):
        self.command, self.spec, self.args = (), None, None
        self.taken, self.data, self.notes, self.reports = False, None, [], []
        self.coverage, self.adoption, self.findings = "not_evaluated", "not_evaluated", {}

    def start(self, command, args):
        self.command, self.spec, self.args = command, COMMANDS[command], args
        if self.spec.rule:
            self.coverage = "unavailable"

    @property
    def root(self) -> Path | None:
        """The run the command resolved, or the one it created."""
        path = getattr(self.args, "run_path", None)
        if path is None and isinstance(self.data, dict) and isinstance(self.data.get("run"), str):
            path = Path(self.data["run"])
        return path

    def take(self, data):
        notes = []
        value = json_safe(data, notes)
        json.dumps(value, allow_nan=False)  # fail inside the handler, before the envelope holds the value
        self.data, self.notes, self.taken = value, notes, True
        fields = data if isinstance(data, dict) else {}
        self.find_reports(fields)
        if self.spec.rule:
            from .job_assessment import classify
            try:
                review = core.read_json(Path(fields["edit_report"])) if fields.get("edit_report") else None
                self.coverage, self.adoption, self.findings = classify(self.spec.rule, vars(self.args), fields, review)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                self.coverage, self.adoption, self.findings = "unavailable", "not_evaluated", {}
                self.notes.append(f"result not assessed: {type(exc).__name__}: {exc}")

    def find_reports(self, fields):
        self.reports = []
        for item in self.spec.reports:
            value = fields.get(item)
            if "/" in item:
                try:
                    value = item.format_map({**vars(self.args), **fields})
                except KeyError:
                    continue
            for path in value if isinstance(value, list) else [value]:
                path = path.get("path") if isinstance(path, dict) else path
                if isinstance(path, str):
                    self.reports.append(_artifact(Path(path).stem if "/" in item else item,
                                                  (self.root or Path()) / path))


def _artifact(role, path) -> dict:
    """A report that cannot be read keeps its path with a null hash."""
    try:
        digest, size = core.sha256_file(path), path.stat().st_size
    except OSError:
        digest = size = None
    return {"role": role, "path": str(path), "sha256": digest, "bytes": size}


def _counts(*sources) -> dict:
    """Integer fields, and objects that hold only integers."""
    return {k: v for source in sources for k, v in source.items()
            if type(v) is int or isinstance(v, dict) and v and all(type(n) is int for n in v.values())}


def _call(got, parser, argv, invoke) -> tuple:
    """(exit code, error or None) with the exit code the command has without --json."""
    try:
        a = parser.parse_args(argv)
        got.start(command_of(parser, a), a)
        if a.cmd == "diff":
            a.json = True
        return invoke(a, argv) or 0, None
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            code, message = exc.code or 0, getattr(exc, "message", None)
        else:
            code, message = 1, str(exc.code)
            print(message, file=sys.stderr)
        kind = "usage" if got.spec is None else "refused" if code == 2 else "failed"
        return code, {"type": kind, "message": message} if code else None
    except Exception as exc:
        traceback.print_exc()
        return 1, {"type": type(exc).__name__, "message": str(exc)}


def _reason(fields: dict) -> str | None:
    """Why a command that ended without an exception did not succeed, in the words of its own result."""
    def part(name):
        return fields[name] if isinstance(fields.get(name), dict) else {}
    for text in (fields.get("error"), fields.get("reason"), fields.get("delete_error"), part("route").get("error")):
        if isinstance(text, str) and text:
            return text
    for rows in (fields.get("errors"), fields.get("blockers"), part("verdict").get("reasons"), fields.get("unchecked")):
        rows = rows if isinstance(rows, list) else []
        if said := [str(r.get("reason") or r) if isinstance(r, dict) else str(r) for r in rows]:
            return "; ".join(said)
    return None


def run(parser, argv, invoke) -> int:
    """Run invoke(args, argv) with stdout captured, print the envelope and return the command's exit code."""
    from . import __version__
    got, stdout = _Result(), io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="replace", newline="")
    with contextlib.redirect_stdout(stdout), core.observe_json(got.take, silent=True):
        code, error = _call(got, parser, argv, invoke)
    stdout.flush()
    text = stdout.buffer.getvalue().decode("utf-8").replace("\r\n", "\n")
    spec, data = got.spec, got.data
    fields = data if isinstance(data, dict) else {}
    if spec and error is None and not got.taken:
        got.find_reports({})  # text commands that only write a file
        if code == 0 and spec.form != "raw" and not got.reports:
            got.notes.append("the command gave no structured result")
    refused = code == 2 and (error is not None or spec.kind not in RELAYS_EXIT)
    if code and error is None and (message := _reason(fields)):
        error = {"type": "refused" if refused else "failed", "message": message}
    adoptable = spec is not None and spec.kind in ADOPTABLE
    root = got.root
    envelope = {
        "schema": SCHEMA, "kai_version": __version__, "command": list(got.command), "kind": spec and spec.kind,
        "run_id": root.name if root else getattr(got.args, "run_id", None) or fields.get("run_id"),
        "exit_code": code, "execution": "completed" if code == 0 else "refused" if refused else "failed",
        "error": error, "coverage": got.coverage,
        "adoption": {"status": got.adoption if adoptable else "not_applicable",
                     "blocking_count": got.findings.get("blocking_count"), "eligible_without_approval": False},
        "counts": _counts(fields, fields.get("drc_final") or {}, got.findings), "reports": got.reports,
        "notes": got.notes, "messages": text.removesuffix("\n").split("\n") if text else [], "data": data,
    }
    print(json.dumps(envelope, indent=1, allow_nan=False))
    return code
