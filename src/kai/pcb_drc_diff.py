"""Diagnostic difference of two KiCad 10 DRC JSON reports (kicad-cli pcb drc --format json).

Public API (CLI wiring belongs to P10): drc_diff(base_report, new_report) ->
P1 result envelope. Reports are dicts or JSON paths. The result is a
diagnostic only: it never sets or replaces the acceptance gate
(acceptance.acceptance_gate, drc_regressions), the final verdict or a
release status, and nothing here writes run state.

Identity: an entry of violations, unconnected_items or schematic_parity is
identified by (category, status, severity, type, sorted item UUIDs); status
is "excluded" for KiCad's excluded flag, else "active". Entries are parsed
with the acceptance gate's own helpers (acceptance._brief and
acceptance._violation_key: check type plus item KIIDs, never descriptions,
which KiCad localises). Descriptions, positions and exclusion comments are
presentation only. Entries are matched as multisets, as often as they occur;
when an identity occurs more often on one side, the surplus occurrences in
report order are the additions/removals (their presentation fields are those
occurrences', identical identities are otherwise indistinguishable).

data: added / removed (entries with identity and presentation fields);
reclassified (presentation cross-reference of a removal and an addition with
equal category, type and item UUIDs whose severity or exclusion status
changed; both stay counted as removal and addition); counts (rows per
category, status, severity and type with base, new and delta); totals (per
category and status); matched (number of identity-matched pairs).

Equal terms: both reports must declare the KiCad DRC schema, the same KiCad
10 version, mm coordinates and the same included_severities; every item
needs a full UUID (else completeness "incomplete"). Severity metadata is
checked against KiCad 10's report writer: included_severities are unique names
from error/warning/exclusion, entry severities error or warning, every active
entry's severity is included and excluded entries require "exclusion";
a contradicting report is refused. Other malformed input is an "error" result. Differing ignored_checks are reported with a warning
(types ignored on one side cannot appear there) but not refused. Without the
"exclusion" severity, excluded entries are not in the reports:
data.excluded_reported is false. KiCad does not record whether schematic
parity was checked, so an empty parity list may mean "not checked".
"""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import uuid

from .acceptance import _brief, _violation_key
from .pcb_contract import ContractError
from .pcb_diff import _Incomplete


VERSION = "kai.pcb-drc-diff/1"
DRC_SCHEMA = "https://schemas.kicad.org/drc.v1.json"
CATEGORIES = ("violations", "unconnected_items", "schematic_parity")
# KiCad 10 drc_report.cpp: included_severities lists only these; entry severities are the board's check
# severities (error or warning; ignored checks produce no entries, excluded ones keep their check severity).
INCLUDED_SEVERITIES = ("error", "warning", "exclusion")
SEVERITIES = ("error", "warning")
DIAGNOSTIC = "Diagnostic only: does not replace the acceptance gate, final verdict or release status."


def _load(value, role):
    if isinstance(value, (str, Path)):
        raw = Path(value).read_bytes()
        return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()
    if isinstance(value, dict):
        raw = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
        return value, hashlib.sha256(raw).hexdigest()
    raise ContractError(f"/{role}", "expected a DRC report object or JSON path")


def _full_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _validate(report, role):
    p = "/" + role
    if not isinstance(report, dict):
        raise ContractError(p, "expected DRC report object")
    if report.get("$schema") != DRC_SCHEMA:
        raise ContractError(p + "/$schema", f"expected {DRC_SCHEMA}")
    version = report.get("kicad_version")
    if not isinstance(version, str) or not re.fullmatch(r"10\.\d+(\.\d+)*", version):
        raise ContractError(p + "/kicad_version", "expected a KiCad 10 report")
    if report.get("coordinate_units") != "mm":
        raise ContractError(p + "/coordinate_units", "expected mm")
    included = report.get("included_severities")
    if (not isinstance(included, list) or any(s not in INCLUDED_SEVERITIES for s in included)
            or len(set(included)) != len(included)):
        raise ContractError(p + "/included_severities", f"expected unique names from {INCLUDED_SEVERITIES}")
    ignored = report.get("ignored_checks")
    if not isinstance(ignored, list) or any(not isinstance(c, dict) or not isinstance(c.get("key"), str)
                                            for c in ignored):
        raise ContractError(p + "/ignored_checks", "expected objects with a check key")
    for category in CATEGORIES:
        entries = report.get(category)
        if not isinstance(entries, list):
            raise ContractError(f"{p}/{category}", "expected array")
        for i, v in enumerate(entries):
            q = f"{p}/{category}/{i}"
            if not isinstance(v, dict):
                raise ContractError(q, "expected object")
            if not isinstance(v.get("type"), str) or not v["type"]:
                raise ContractError(q + "/type", "expected check type")
            if v.get("severity") not in SEVERITIES:
                raise ContractError(q + "/severity", f"expected one of {SEVERITIES}")
            if not isinstance(v.get("excluded", False), bool):
                raise ContractError(q + "/excluded", "expected boolean")
            # KiCad filters every category by included_severities; excluded markers carry "exclusion".
            if v.get("excluded", False):
                if "exclusion" not in included:
                    raise ContractError(q + "/excluded", "excluded entry in a report without the exclusion "
                                                         "severity; contradictory report")
            elif v["severity"] not in included:
                raise ContractError(q + "/severity", f"active {v['severity']} entry in a report whose "
                                                     f"included_severities are {included}; contradictory report")
            if not isinstance(v.get("items"), list) or any(not isinstance(item, dict) for item in v["items"]):
                raise ContractError(q + "/items", "expected array of objects")
            for j, item in enumerate(v["items"]):
                if not _full_uuid(item.get("uuid")):
                    raise _Incomplete(f"{q}/items/{j}/uuid", "item without a full UUID; identity unknown")


def validate_drc_report(report, role="report", *, require_all_severities=False):
    """Validate the shared KiCad report contract, optionally requiring every severity to be reported."""
    _validate(report, role)
    if require_all_severities and set(report["included_severities"]) != set(INCLUDED_SEVERITIES):
        raise ContractError(f"/{role}/included_severities", "complete DRC evidence requires error, warning and exclusion")
    return report


def _entries(report):
    out = []
    for category in CATEGORIES:
        for v in report[category]:
            brief = _brief(v)
            status = "excluded" if v.get("excluded") else "active"
            kind, uuids = _violation_key(brief)
            entry = {"category": category, "status": status, "severity": brief["severity"], "type": kind,
                     "item_uuids": list(uuids), "description": brief["description"], "items": brief["items"]}
            if v.get("comment"):
                entry["comment"] = v["comment"]
            out.append(((category, status, brief["severity"], kind, uuids), entry))
    return out


def _compute(base, new, warnings, clock=None):
    for key in ("kicad_version", "coordinate_units"):
        if base[key] != new[key]:
            raise ContractError("/new_report/" + key, f"reports differ in {key}; not comparable on equal terms")
    if set(base["included_severities"]) != set(new["included_severities"]):
        raise ContractError("/new_report/included_severities",
                            "reports include different severities; not comparable on equal terms")
    ignored = {role: sorted({c["key"] for c in r["ignored_checks"]}) for role, r in (("base", base), ("new", new))}
    added_checks = sorted(set(ignored["new"]) - set(ignored["base"]))
    removed_checks = sorted(set(ignored["base"]) - set(ignored["new"]))
    if added_checks or removed_checks:
        warnings.append(f"ignored checks differ (newly ignored {added_checks}, no longer ignored {removed_checks}); "
                        "differences of those types reflect rule settings")
    excluded_reported = "exclusion" in base["included_severities"]
    if not excluded_reported:
        warnings.append("reports exclude the 'exclusion' severity; excluded entries are not compared")
    warnings.append("KiCad does not record whether schematic parity was checked; an empty parity list "
                    "may mean not checked.")
    groups = (defaultdict(list), defaultdict(list))
    for side, report in zip(groups, (base, new)):
        for key, entry in _entries(report):
            if clock is not None:
                clock.check()
            side[key].append(entry)
    added, removed, matched = [], [], 0
    for key in sorted(groups[0].keys() | groups[1].keys()):
        if clock is not None:
            clock.check()
        b, n = groups[0].get(key, []), groups[1].get(key, [])
        matched += min(len(b), len(n))
        removed.extend(b[len(n):])
        added.extend(n[len(b):])
    pending = defaultdict(list)
    for e in removed:
        pending[(e["category"], e["type"], tuple(e["item_uuids"]))].append(e)
    reclassified = []
    for e in added:
        candidates = pending.get((e["category"], e["type"], tuple(e["item_uuids"])))
        if candidates:
            before = candidates.pop(0)
            reclassified.append({"category": e["category"], "type": e["type"], "item_uuids": e["item_uuids"],
                                 "before": {"status": before["status"], "severity": before["severity"]},
                                 "after": {"status": e["status"], "severity": e["severity"]}})
    counts = [Counter(), Counter()]
    for side, group in zip(counts, groups):
        for key, entries in group.items():
            side[key[:4]] += len(entries)
    rows = [{"category": c, "status": s, "severity": sev, "type": t, "base": counts[0][k], "new": counts[1][k],
             "delta": counts[1][k] - counts[0][k]}
            for k in sorted(counts[0].keys() | counts[1].keys()) for c, s, sev, t in (k,)]
    totals = {}
    for row in rows:
        total = totals.setdefault(row["category"], {}).setdefault(row["status"], {"base": 0, "new": 0, "delta": 0})
        for field in ("base", "new", "delta"):
            total[field] += row[field]
    return {
        "model": VERSION, "authority": "diagnostic",
        "identity": ["category", "status", "severity", "type", "item_uuids"],
        "kicad_version": base["kicad_version"], "included_severities": sorted(base["included_severities"]),
        "excluded_reported": excluded_reported,
        "ignored_checks": {**ignored, "added": added_checks, "removed": removed_checks},
        "added": added, "removed": removed, "reclassified": reclassified, "matched": matched,
        "counts": rows, "totals": totals,
    }


def drc_diff(base_report, new_report, *, budgets=None) -> dict:
    """Diff two KiCad 10 DRC reports by identity; return a diagnostic P1 result envelope."""
    from .pcb_query import Budgets, check_budgets, check_input_size, execute
    budgets = Budgets() if budgets is None else budgets
    parameters = {"budgets": check_budgets(budgets)}
    def compute(clock, hashes, warnings):
        warnings.append(DIAGNOSTIC)
        hashes.update(base_report=None, new_report=None)
        reports = []
        for role, value in (("base_report", base_report), ("new_report", new_report)):
            clock.check()
            check_input_size(value, role, budgets)
            report, hashes[role] = _load(value, role)
            _validate(report, role)
            reports.append(report)
        clock.check()
        return _compute(*reports, warnings, clock=clock)
    return execute(VERSION, __file__, parameters, budgets, compute)
