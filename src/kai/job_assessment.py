"""Small worker-generated summaries. Neither stdout nor an exit code grants design approval.

`classify` is the decision jobs share with `kai --json` (cli_result)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from . import core, pcb_io
from .job_inputs import digest
from .job_schema import relative_path


SCHEMA = "kai.job-assessment/1"
MAX_BYTES = 64 * 1024


def classify(name, p, data, review=None):
    """(coverage, adoption, findings) of operation `name` from its result `data`; `review` is a stage's edit report."""
    coverage, adoption = "unavailable", "not_evaluated"
    findings = {}
    if name in ("run.start", "run.status", "stage.prepare"):
        coverage = "skipped"  # None of these checks the design.
    elif name == "check.final":  # a FAIL verdict is a completed check
        if verdict := (data.get("verdict") or {}).get("status"):
            coverage = "complete" if verdict in ("PASS", "FAIL") else "partial"
            findings = {"verdict": verdict, "source_acceptable": data.get("source_acceptable") is True}
    elif name.startswith("check."):
        if data.get("report") or data.get("parsed"):
            coverage = "complete"
            for key in ("unconnected_count", "parity_count", "component_count", "net_count",
                        "clean", "unchecked", "portability"):
                if type(data.get(key)) in (int, bool):
                    findings[key] = data[key]
            if name == "check.libcheck":
                if (not data.get("load_ran") or data.get("load_failed") or data.get("unchecked")
                        or (p.get("erc") and not (data.get("impact") or {}).get("complete"))):
                    coverage = "partial"
            elif name in ("check.erc", "check.drc"):
                if data.get("ignored_checks") or not isinstance(data.get("by_severity"), dict):
                    coverage = "partial"
                findings["by_severity"] = {k: n for k, n in data.get("by_severity", {}).items()
                                           if k in ("error", "warning", "exclusion", "info") and type(n) is int}
                findings["ignored_checks"] = len(data.get("ignored_checks") or [])
    elif name.startswith("pcb."):
        if data.get("result"):
            coverage = "complete" if data.get("ok") and data.get("completeness") == "complete" else "partial"
            findings = {key: len(data.get(key) or []) for key in ("errors", "warnings")}
    elif name == "stage.route":
        if data.get("id"):
            successful = bool((data.get("route") or {}).get("ok"))
            evaluation = data.get("evaluation") or {}
            integrity = (evaluation.get("integrity") or {}).get("ok") is True
            findings = {"route_ok": successful, "integrity_ok": integrity}
            coverage = "complete" if successful and evaluation else "partial"
            adoption = "needs_review" if successful and integrity else "blocked"
            if data.get("source_revision") or data.get("derived_edit"):
                check = data.get("derived_edit_check") or {}
                blockers = (check.get("acceptance") or {}).get("blocking")
                if (not data.get("derived_edit") or data.get("derived_edit_status") != "checked"
                        or not isinstance(blockers, list)):
                    coverage, adoption = "partial", "blocked"
                else:
                    findings["blocking_count"] = len(blockers)
                    if blockers:
                        adoption = "blocked"
                    if "drc" not in check:
                        coverage = "partial"
    elif name == "stage.sync" and not data.get("edit_report"):
        coverage = "skipped"
        if data.get("blockers"):
            findings["blocking_count"] = len(data["blockers"])
            adoption = "blocked"
    elif review is not None:
        from .edit import edit_regressions
        blockers = review["acceptance"]["blocking"]
        findings = {"blocking_count": len(blockers), "regression_count": len(edit_regressions(review))}
        coverage = "complete" if "drc" in review else "partial"
        adoption = "blocked" if blockers else "needs_review"
    return coverage, adoption, findings


class Assessment:
    def __init__(self, operation, request):
        self.operation = operation
        self.request = request
        self.data = {}
        self.output = None

    def observe(self, data):
        self.output = data
        if isinstance(data, dict):
            # Keep references only until dispatch returns. Never copy raw reports into the receipt.
            self.data = data

    def publish(self, code):
        from .edit import EDIT_MARKER
        from .run import Run
        op, data = self.operation, self.data
        name, p = self.request["operation"], self.request["parameters"]
        evidence, review = [], None

        def record(path):
            evidence.append(op.artifact(Path(path)))

        def record_edit():
            run = Run(op.root)
            root = op.root / "scratch" / "edit" / p["label"]
            record(root / EDIT_MARKER)
            board = root / run.project_files()["pcb"].relative_to(run.tree())
            pcb_io._safe(run, board, required=name != "stage.prepare")
            if board.exists():
                record(board)

        if name == "check.final":  # its evidence is final.json, unless a later final replaced it
            path = op.root / "reports" / "final.json"
            final = core.read_json(path) or {}
            if final.get("at") and (final["at"], final.get("verdict")) == (data.get("at"), data.get("verdict")):
                record(path)
        elif name.startswith("check."):
            if path := data.get("report") or data.get("parsed"):
                record(path)
        elif name.startswith("pcb."):
            if data.get("result"):
                record(data["result"])
                for path in (data.get("geometry"), data.get("listing_file"), *(data.get("files") or [])):
                    if path:
                        record(path)
        elif name == "stage.prepare":
            record_edit()
        elif name == "stage.route":
            if data.get("id"):
                from .routing import candidate_paths
                record(op.root / "candidates" / relative_path(data["id"]) / "candidate.json")
                if (data.get("route") or {}).get("ok"):
                    _, board = candidate_paths(Run(op.root), data)
                    record(board)
        elif name.startswith("stage."):
            if data.get("result"):
                record(data["result"])
            if data.get("edit_report") or (code == 0 and name != "stage.sync"):
                report = op.root / "reports" / f"edit-{p['label']}.json"
                record(report)
                record_edit()
                review = core.read_json(report)
        coverage, adoption, findings = classify(name, p, data, review)
        if name == "check.final" and not evidence:
            coverage, findings = "unavailable", {}

        summary = {"schema": SCHEMA, "run_id": op.root.name, "job_id": op.identity, "operation": name,
                   "request_sha256": digest(self.request), "expected_inputs": self.request.get("expected_inputs"),
                   "exit_code": code, "execution": "completed" if code == 0 else "failed",
                   "coverage": coverage, "findings": findings, "adoption": adoption, "evidence": evidence}
        payload = json.dumps(summary, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(payload) > MAX_BYTES:
            raise ValueError("job assessment exceeds the bounded summary size")
        return op.publish_artifact(op.directory / "assessment.json", payload)


def verify(directory, state, request, receipt, exit_code):
    """Verify the terminal reference, request and artifact contents without trusting log text."""
    terminal = receipt.get("terminal") or {}
    expected = "completed" if exit_code == 0 else "failed"
    ref = (terminal.get("result") or {}).get("assessment")
    root = directory.parents[2]
    run = SimpleNamespace(path=root)
    path = pcb_io._safe(run, directory / "assessment.json", required=True)
    if (not isinstance(ref, dict) or terminal.get("outcome") != expected
            or (terminal.get("result") or {}).get("exit_code") != exit_code
            or ref.get("path") != path.relative_to(root).as_posix()
            or path.stat().st_size > MAX_BYTES or core.sha256_file(path) != ref.get("sha256")):
        raise ValueError("missing or changed assessment receipt")
    doc = json.loads(path.read_text(encoding="utf-8"))
    if (doc["schema"], doc["job_id"], doc["run_id"], doc["operation"], doc["execution"], doc["exit_code"],
        doc["request_sha256"], doc["expected_inputs"]) != (
            SCHEMA, state["job_id"], state["run_id"], state["operation"], expected, exit_code,
            digest(request), request.get("expected_inputs")):
        raise ValueError("assessment identity, input or outcome mismatch")
    if state.get("request_sha256", doc["request_sha256"]) != doc["request_sha256"]:
        raise ValueError("assessment request changed after submission")
    for item in doc["evidence"]:
        file = pcb_io._safe(run, root / relative_path(item["path"]), required=True)
        if file.stat().st_size != item["bytes"] or core.sha256_file(file) != item["sha256"]:
            raise ValueError("stale assessment evidence")
    return doc
