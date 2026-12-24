"""kai evidence: the saved evidence of a run in one read-only view, each source current, stale or not run.

Ordinary and strict DRC and ERC, excluded and ignored checks, the analyzer findings `kai advisory` labelled, cut lands
and the dispositions given to them stand side by side, so that a clean ordinary DRC is not read as a clean board. The
view starts no KiCad and writes nothing. A result counts as current only when its recorded inputs equal those KiCad
would read now; a stale or missing one shows no counts. Labels and exclusions never lower a count, and what a list
leaves out is counted beside it.
"""
from __future__ import annotations

import sys
from collections import Counter

from . import advisory, dispositions
from .acceptance import (_brief, _project_data, _section, _violation_key, saved_strict, since_start,
                         strict_changes, strict_start, violation_row)
from .board import DRC_FILES, FACTS_FILES, facts_current
from .board_findings import cut_lands, land_text
from .check_inputs import binding_current, erc_key, run_manifest
from .core import die, print_json, read_json
from .rules import ignoring_rules
from .export import _flat, _invalidates, _library_changes, gate_integrity, work_files
from .profiles import run_profile
from .project import cached
from .run import Run, read_journal
from .schematic import summarize_violation_report

SCHEMA = "kai.evidence/1"
_UNREADABLE = (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError)
_NO_BOARD = "no board in this project"


def _final(run: Run, work: dict) -> dict:
    final = read_json(run.reports / "final.json")
    if not final:
        return {"state": "not_run"}
    events = read_journal(run.path)
    last = max((i for i, e in enumerate(events) if e.get("event") == "final"), default=len(events))
    changes, notes = _library_changes(run, final)
    current = (_flat(final.get("work_files")) == _flat(work) and last < len(events)
               and not any(_invalidates(e) for e in events[last + 1:]) and not changes
               and not run.work_pcb_unjournaled())
    return {"state": "current" if current else "stale", "at": final.get("at"),
            "verdict": (final.get("verdict") or {}).get("status"), **({"notes": notes} if notes else {})}


def _counts(violations: list) -> dict:
    return dict(sorted(Counter(v["type"] for v in violations).items()))


def _quiet_rules(run: Run) -> list[str]:
    return ignoring_rules(run.project_files("work")["pro"].with_suffix(".kicad_dru"))


def _drc(run: Run, inputs: dict) -> tuple[dict, dict | None]:
    """(row, raw KiCad report when current)"""
    if not (run.reports / DRC_FILES[0]).is_file():
        return {"state": "not_run"}, None
    if not binding_current(read_json(run.reports / "drc-work.inputs.json"), inputs, run.reports, DRC_FILES):
        return {"state": "stale"}, None
    s, raw = (read_json(run.reports / name) for name in DRC_FILES)
    excluded: dict = {}
    counted = {"violations": 0, "unconnected_items": 0, "schematic_parity": 0}  # not excluded (the summary adds both)
    for kind in counted:
        for v in raw[kind]:
            if v.get("excluded"):
                excluded.setdefault(v["type"], Counter())[v.get("comment") or "no comment"] += 1
            else:
                counted[kind] += 1
    return {"state": "current", "by_severity": s["by_severity"], "by_type": s["by_type"],
            "unconnected": counted["unconnected_items"], "parity": counted["schematic_parity"],
            "excluded": sum(n for c in excluded.values() for n in c.values()),
            "excluded_by_type": {t: dict(c) for t, c in sorted(excluded.items())},
            "ignored_checks": s["ignored_checks"], "ignoring_custom_rules": _quiet_rules(run)}, raw


def _strict(run: Run, state: str, strict: dict | None, raw: dict | None, start: dict | None) -> dict:
    if strict is None:
        return {"state": state}
    found = strict["violations"] + strict["unconnected"] + strict.get("parity", [])
    row = {"state": "current", "violations": len(found), "by_type": _counts(found),
           "excluded": len(strict["excluded"] + strict.get("parity_excluded", [])), "raised": strict["raised"],
           "not_raised": strict["not_raised"], "ignoring_custom_rules": _quiet_rules(run)}
    if strict["not_raised"] or "parity" not in strict:
        row.update(state="incomplete", reason="checks KiCad still ignores: " + ", ".join(strict["not_raised"])
                   if strict["not_raised"] else "made without schematic parity (kai drc --strict includes it)")
    if raw is not None:
        ordinary = [_brief(v) for k in ("violations", "unconnected_items", "schematic_parity") for v in raw[k]
                    if not v.get("excluded")]
        more = Counter(map(_violation_key, found)) - Counter(map(_violation_key, ordinary))
        row["only_in_strict"] = more.total()
    if start and "parity" in strict:
        row["since_start"] = since_start(start, strict)
    return row


def _erc(run: Run, inputs: dict, name: str) -> tuple[dict, dict | None]:
    """(row, saved summary when current)"""
    s = cached(run, name, erc_key(inputs, name))
    if s is None:
        return {"state": "stale" if (run.reports / f"{name}.json").is_file() else "not_run"}, None
    row = {"state": "current", "by_severity": s["by_severity"], "by_type": s["by_type"],
           "excluded_by_type": s["excluded_by_type"], "ignored_checks": s["ignored_checks"],
           **({"raised": s["strict_raised_rules"]} if s["strict_raised_rules"] else {})}
    if name.endswith("-strict") and s["ignored_checks"]:
        row.update(state="incomplete", reason="checks KiCad still ignores: " + ", ".join(s["ignored_checks"]))
    return row, s


def _erc_items(run: Run, inputs: dict, s: dict, files: dict) -> list:
    """The items of the strict ERC. The summary has no UUIDs: they come from the raw report, which must be the one the
    summary was made of; ValueError when it is not."""
    raw = read_json(run.reports / "erc-work-strict.raw.json")
    if raw is None or any(s.get(k) != v for k, v in summarize_violation_report(raw, "erc").items()):
        raise ValueError("the saved raw report is missing or is not the one of the strict ERC summary")
    texts = {p: (run.tree("work") / p).read_text(encoding="utf-8", errors="replace").lower()
             for p, h in inputs["files"].items() if h and p.endswith(".kicad_sch")}
    return [dispositions.erc_item(v, sheet, s, inputs, files, texts)
            for sheet in raw["sheets"] for v in sheet["violations"] if not v.get("excluded")]


def _advisory(run: Run, strict: dict | None) -> tuple[dict, dict | None]:
    state, report, reason, command = advisory.saved(run, strict)
    if report is None:
        return {"state": state, **({"reason": reason} if reason else {}), "refresh": f"{command} {run.path.name}"}, None
    s = report["summary"]
    at_cap = sorted(r for r, e in (s["analyzer_lists"] or {}).items() if e["at_cap"])
    row = {"state": "current", "findings": s["findings"], "labels": s["labels"], "kai_only": s["kai_only"],
           "analyzer_lists_at_cap": at_cap if s["analyzer_known"] else "unknown analyzer version"}
    if not s["analyzer_known"] or not all(r["complete"] for r in s["whole_board"].values()):
        row["state"] = "incomplete"
        row["reason"] = "unknown analyzer version" if not s["analyzer_known"] else "unsupported geometry on the board"
    return row, report


def _advisory_items(report: dict, files: dict, board: dict, strict_items: list) -> tuple[list, list, int]:
    """(open findings, contradicted ones, how many overlaps only kai found are left out because the strict DRC items
    already list them)"""
    known = report["inputs"]["analyzer_sha256"]
    items = [dispositions.advisory_item(r, (known, known == advisory.ANALYZER_SHA256), files, board)
             for r in report["findings"] + report["kai_only"]]
    listed = [(i["subject"]["type"], set(i["subject"]["items"])) for i in strict_items]

    def twice(item):
        objects = set(item["show"]["objects"])
        parts = {u for u in objects if board["items"].get(u, {}).get("type") != "zone"}
        return item["show"]["found_by"] == "kai" and any(
            type_ == advisory.CHECKED[item["show"]["rule"]] and uuids <= objects and uuids & parts
            for type_, uuids in listed)
    shown = [i for i in items if not twice(i)]
    return ([i for i in shown if i["show"]["label"] != "contradicted"],
            [i for i in shown if i["show"]["label"] == "contradicted"], len(items) - len(shown))


def _lands(run: Run, inputs: dict) -> tuple[dict, dict | None]:
    if not (run.reports / FACTS_FILES[0]).is_file():
        return {"state": "not_run"}, None
    record = read_json(run.reports / "facts-work.inputs.json")
    facts = read_json(run.reports / FACTS_FILES[0])
    if (not binding_current(record, inputs, run.reports, FACTS_FILES) or not facts_current(facts)
            or not facts.get("kicad_version")):
        return {"state": "stale"}, None
    lands = cut_lands(facts)
    row = {"state": "current", "cut_lands": len(lands["numbered"]), "cut_unnumbered_pads": len(lands["unnumbered"]),
           "pads_off_board": len({land["id"] for land in lands["off_board"]})}
    if not facts["has_board_outline"]:
        row.update(state="incomplete", reason="no valid board outline: edge cuts cannot be measured")
    return row, facts


def _land_items(run: Run, facts: dict, files: dict) -> list:
    rules = _section(_section(_section(_project_data(run.project_files("work")["pro"]), "board"),
                              "design_settings"), "rules")
    minimums = {k: rules.get(k) for k in ("min_copper_edge_clearance", "min_hole_clearance")}
    named = {(land["id"], land["layer"]): land for land in cut_lands(facts)["numbered"]}
    return [dispositions.cut_land_item(facts, fp, pad, land, minimums, files, land_text(named[key]))
            for fp in facts["footprints"] for pad in fp["pads"] for land in pad.get("land") or ()
            if (key := (pad["id"], land["layer"])) in named]


# row name -> (kind of its items, command that refreshes it)
_ROWS = {"final": (None, "kai final {run}"), "gate": (None, None), "drc": (None, "kai drc {run}"),
         "drc_strict": ("drc_item", "kai drc {run} --strict"), "erc": (None, "kai erc {run}"),
         "erc_strict": ("erc_item", "kai erc {run} --strict"), "advisory": ("advisory", "kai advisory {run}"),
         "lands": ("cut_land", "kai facts {run}")}


def _unreadable(exc: Exception) -> dict:
    return {"state": "unreadable", "reason": f"{type(exc).__name__}: {exc}"[:240]}


def observe(run: Run) -> dict:
    """{consistency, assembly_layout, rows, found: numbered items with their inputs, items: the same labelled and in
    the order of _rank, contradicted: rows without id of the findings kai closed}. Read only.

    consistency: `stable`, `unstable` (files changed while they were read) or `unreadable` (the inputs of the checks
    cannot be read, so no saved result can be judged)."""
    def read_inputs():
        return work_files(run), {op: run_manifest(run, op) for op in ("drc", "erc")}
    layout = run_profile(run).get("assembly_layout")
    try:
        work, inputs = read_inputs()
    except _UNREADABLE as exc:
        rows = {name: _unreadable(exc) for name in (*_ROWS, "dispositions")}
        rows["gate"]["status"] = "unreadable"
        return {"consistency": "unreadable", "assembly_layout": layout, "rows": rows, "found": [], "items": [],
                "contradicted": []}
    rows, found, contradicted, sources = {}, [], [], {}
    files = {"project": work["pro"]["sha256"], "rules": work["dru"]["sha256"], "work": _flat(work)}

    def row(name, read, default=None):
        """read() -> row or (row, value); what cannot be read is a state of its own, never a clean row."""
        try:
            got = read()
        except _UNREADABLE as exc:
            got = _unreadable(exc)
        rows[name], value = got if isinstance(got, tuple) else (got, default)
        return value

    row("final", lambda: _final(run, work))

    def read_gate():
        gate = gate_integrity(run, current_work=work)
        return {"state": "current", "status": gate["status"], "recorded": gate["recorded_status"]}
    row("gate", read_gate)
    rows["gate"].setdefault("status", "unreadable")
    if work["pcb"]["sha256"]:
        raw = row("drc", lambda: _drc(run, inputs["drc"]))
        strict = None

        def read_strict():
            nonlocal strict
            state, strict = saved_strict(run, inputs["drc"])
            return _strict(run, state, strict, raw, strict_start(run))
        row("drc_strict", read_strict)
        sources["advisory"] = row("advisory", lambda: _advisory(run, strict))
        sources["cut_land"] = row("lands", lambda: _lands(run, inputs["drc"]))

        def items():
            records = dispositions.board_records(run.project_files("work")["pcb"].read_bytes())
            if strict and rows["drc_strict"]["state"] in ("current", "incomplete"):
                found.extend(dispositions.drc_item(v, strict, inputs["drc"], strict["kicad_version"], files, records)
                             for v in strict["violations"] + strict["unconnected"] + strict.get("parity", []))
            if report := sources["advisory"]:
                judged, closed, twice = _advisory_items(report, files, records, found)
                found.extend(judged)
                contradicted.extend({"id": None, "text": i["text"], "state": "contradicted", **i["show"]}
                                    for i in closed)
                rows["advisory"]["kai_only_in_strict_drc"] = twice
            if facts := sources["cut_land"]:
                found.extend(_land_items(run, facts, files))
        try:
            items()
        except _UNREADABLE as exc:
            found.clear()
            contradicted.clear()
            rows["items"] = _unreadable(exc)
    else:
        rows.update({name: {"state": "not_run", "reason": _NO_BOARD}
                     for name in ("drc", "drc_strict", "advisory", "lands")})
    for name in ("erc", "erc_strict"):
        sources[name] = row(name, lambda name=name: _erc(run, inputs["erc"],
                                                         name.replace("erc", "erc-work", 1).replace("_", "-")))
    if sources["erc_strict"]:
        try:
            found.extend(_erc_items(run, inputs["erc"], sources["erc_strict"], files))
        except _UNREADABLE as exc:
            rows["erc_strict"].update(items_unavailable=_unreadable(exc)["reason"],
                                      refresh=f"kai erc {run.path.name} --strict --force")
    for item in found:
        item["inputs"]["assembly_layout"] = layout
    found = dispositions.numbered(found)
    try:
        entries = dispositions.load(run)
        rows["dispositions"] = {"state": "current", "entries": len(entries)}
    except ValueError as exc:
        entries = {}
        rows["dispositions"] = {"state": "unreadable", "reason": str(exc)}
    items = sorted(dispositions.labelled(found, entries), key=_rank)
    seen = {i["id"] for i in found}
    for name, (kind, command) in _ROWS.items():
        r = rows[name]
        if r["state"] in ("stale", "not_run", "unreadable") and command and r.get("reason") != _NO_BOARD:
            r.setdefault("refresh", command.format(run=run.path.name))
        reads = "drc" if name == "lands" else name.split("_")[0]
        if unbound := inputs.get(reads, {}).get("unbound"):
            r["unbound_inputs"] = unbound
        if kind is None:
            continue
        r["kind"] = kind
        mine = [i["state"] for i in items if i["id"].startswith(kind + ":")]
        given = [e for e in entries.values() if e["kind"] == kind]
        if (r["state"] in ("current", "incomplete") and "items_unavailable" not in r
                and (name == "erc_strict" or "items" not in rows)):
            r["items"] = {"total": len(mine), **{s: mine.count(s) for s in dispositions.STATES}}
            if name == "advisory":
                r["unjudged_info"] = sum(map(_quiet, items))
            r["entries_without_item"] = sorted(e["id"] for e in given if e["id"] not in seen)
        elif given:
            r["entries_not_judged"] = len(given)
    try:
        stable = read_inputs() == (work, inputs)
    except _UNREADABLE:
        stable = False
    return {"consistency": "stable" if stable else "unstable", "assembly_layout": layout, "rows": rows,
            "found": found, "items": items, "contradicted": contradicted}


def _rank(row: dict) -> tuple:
    """Expired first, then unresolved or conflicting, confirmed, open and labelled; the more severe first in each. An
    unknown severity stands right after the errors."""
    group = (0 if row["state"] == "expired" else 4 if row["state"] in dispositions.CLOSED else
             {"unresolved": 1, "confirmed": 2}.get(row["label"], 3))
    return group, {"critical": 0, "high": 0, "error": 0, "warning": 2, "medium": 2, "low": 3, "info": 3}.get(
        row["severity"], 1)


def _quiet(row: dict) -> bool:
    """An analyzer info entry nobody judged or labelled: listed only on request, else counted."""
    return (row["source"], row["severity"], row["label"], row["state"]) == ("advisory", "info", "open", "open")


# What `kai evidence --only` takes. `open` is the state: the label of the same name only says that kai judged nothing.
ONLY = (*dispositions.STATES, *(label for label in advisory.LABELS if label != "open"), "info", "all")


def _listed(seen: dict, only) -> dict:
    """{items, not_listed} of an observed run: everything that needs a person, or the rows `only` asks for."""
    left = {"contradicted": 0, "info": 0, "other": 0}

    def wanted(row):
        if not only or "all" in only:
            return bool(only) or (row["state"] != "contradicted" and not _quiet(row))
        return ("info" in only and row["severity"] == "info") or (not _quiet(row) and bool(
            {row["state"], row["label"] if row["label"] != "open" else None} & set(only)))
    rows = []
    for row in seen["items"] + seen["contradicted"]:
        if wanted(row):
            rows.append(row)
        else:
            left["info" if _quiet(row) else "contradicted" if row["state"] == "contradicted" else "other"] += 1
    return {"items": rows, "not_listed": left}


def headline(rows: dict) -> str:
    """One line; a source that is not current is named by its state, never by a zero."""
    def part(name, title, text):
        r = rows[name]
        usable = r["state"] in ("current", "incomplete")
        return f"{title} " + (text(r) + (" (incomplete)" if r["state"] == "incomplete" else "") if usable
                              else r["state"].replace("_", " "))

    def severities(r):
        return ", ".join(f"{n} {s}" for s, n in sorted(r["by_severity"].items())) or "0"

    def quiet(r):
        n = len(r["ignoring_custom_rules"])
        return f", custom rules with severity ignore {n}" if n else ""

    def given(r):
        if not (got := r.get("items")):
            return "labels unreadable"
        closed = sum(got[s] for s in dispositions.CLOSED)
        return f"labelled {closed}, open {got['total'] - closed}"

    def since(s):
        opened = (f", unconnected {s['unconnected_before']} -> {s['unconnected_now']}"
                  if s["unconnected_before"] != s["unconnected_now"] else "")
        return (f", new since start {sum(s['new_by_type'].values())}{opened}"
                + (" (other KiCad version)" if "kicad_versions" in s else ""))
    return " | ".join((
        part("final", "Final", lambda r: str(r["verdict"])),
        f"Gate {rows['gate']['status']}",
        part("drc", "DRC", lambda r: f"{severities(r)}, unconnected {r['unconnected']}, parity {r['parity']}, excluded "
                                     f"{r['excluded']}, ignored checks {len(r['ignored_checks'])}{quiet(r)}"),
        part("drc_strict", "Strict DRC", lambda r: f"{r['violations']} ({given(r)}), excluded {r['excluded']}"
             + quiet(r)
             + (since(r["since_start"]) if "since_start" in r else "")),
        part("erc", "ERC", lambda r: f"{severities(r)}, excluded {sum(r['excluded_by_type'].values())}, ignored checks "
                                     f"{len(r['ignored_checks'])}"),
        part("erc_strict", "Strict ERC", lambda r: f"{severities(r)} ({given(r)}), excluded "
                                                   f"{sum(r['excluded_by_type'].values())}"),
        part("advisory", "Advisory", lambda r: ", ".join(
            f"{'not judged' if k == 'open' else k} {r['labels'].get(k, 0)}" for k in advisory.LABELS)
             + f", only kai {r['kai_only']} ({given(r)})"),
        part("lands", "Cut lands", lambda r: f"{r['cut_lands']} ({given(r)})")))


def report_lines(run: Run) -> list[str]:
    """The view as the first section of REPORT.md."""
    seen = observe(run)
    lines = ["## Evidence at a glance", "", "> State of the saved results against the current work files. Labels are a "
             "person's notes on findings that still count; they change no verdict.", "", headline(seen["rows"]), ""]
    if seen["assembly_layout"]:
        lines.append(f"- Assembly layout declared in the run profile: {seen['assembly_layout']}")
    for name, r in seen["rows"].items():
        if r["state"] != "current":
            lines.append(f"- {name}: {r['state'].replace('_', ' ')}" + (f", {r['reason']}" if r.get("reason") else "")
                         + (f" (`{r['refresh']}`)" if r.get("refresh") else ""))
        lines += [f"- {name}: {note}" for note in r.get("notes", ())]
    for i in seen["items"]:
        if given := i.get("disposition"):
            state = f"Expired ({given['category']})" if i["state"] == "expired" else i["state"].capitalize()
            line = (f"{state}: {i['text']} — {given['reason']} ({given['author']}, {given['at']})"
                    + (f"; changed: {', '.join(i['changed_inputs'])}" if "changed_inputs" in i else ""))
            lines.append("- " + " ".join(line.split()))  # free text must not start a line of its own
    if seen["consistency"] == "unstable":
        lines.append("- Files changed while this section was written: make the report again.")
    return lines + [""]


def _totals(runs: list[dict]) -> dict:
    """Sums over several boards, only of sources that are current on every one of them (and, for the states of items,
    whose labels could be read)."""
    out = {}
    for name, *fields in (("drc", "by_severity", "unconnected", "parity", "excluded"), ("drc_strict", "violations", "excluded", "items"),
                          ("erc", "by_severity"), ("erc_strict", "by_severity", "items"),
                          ("advisory", "labels", "items"), ("lands", "cut_lands", "items")):
        for field in fields:
            missing = [r["run_id"] for r in runs
                       if r["rows"][name]["state"] != "current" or field not in r["rows"][name]
                       or (field == "items" and r["rows"]["dispositions"]["state"] != "current")]
            values = [r["rows"][name].get(field) for r in runs]
            if missing:
                out[f"{name}.{field}"] = {"incomplete": missing}
            elif isinstance(values[0], dict):
                total = Counter()
                for value in values:
                    total.update(value)
                out[f"{name}.{field}"] = dict(total)
            else:
                out[f"{name}.{field}"] = sum(values)
    return out


def _since(run: Run, earlier: Run) -> dict:
    """What strict DRC finds in `run` and did not in `earlier`, a run of the same board, and the reverse, from the two
    saved results; compared only when both are current and complete."""
    kept, why = [], []
    for r in (run, earlier):
        try:
            inputs = run_manifest(r, "drc")
            state, strict = saved_strict(r, inputs)
            row = _strict(r, state, strict, None, None)
            if run_manifest(r, "drc") != inputs:
                row = {"state": "unstable"}
        except _UNREADABLE as exc:
            row = _unreadable(exc)
        if row["state"] == "current":
            kept.append(strict)
        else:
            why.append(f"strict DRC of {r.path.name} is {row['state'].replace('_', ' ')}"
                       + (f" ({row['reason']})" if row.get("reason") else "") + f": kai drc {r.path.name} --strict")
    if why:
        return {"run_id": earlier.path.name, "state": "not_compared", "reason": "; ".join(why)}
    now, before = kept

    def rows(found, keys):
        keys, out = Counter(keys), []
        for v in found["violations"] + found["parity"]:
            if keys[key := _violation_key(v)] > 0:
                keys[key] -= 1
                out.append(violation_row(v))
        return out
    new, gone = strict_changes(before, now)
    return {"run_id": earlier.path.name, "state": "compared", **since_start(before, now), "new": rows(now, new),
            "gone": rows(before, gone)}


def _lacking(rows: dict) -> list[str]:
    """The sources whose findings are not all in the items, each with the reason and the command that renews it."""
    out = []
    for name, r in rows.items():
        unread = "items" not in r and r["state"] in ("current", "incomplete")
        if r.get("kind") and (unread or r["state"] != "current"):
            why = (r.get("items_unavailable") or rows["items"]["reason"]) if unread else r.get("reason")
            out.append(f"{name} {'unreadable' if unread else r['state']}" + (f", {why}" if why else "")
                       + (f" ({r['refresh']})" if r.get("refresh") else ""))
    return out


def _template(run: Run, only) -> int:
    """Print the findings without a current label (or those `only` asks for) as a batch for kai disposition."""
    seen = observe(run)
    if seen["consistency"] != "stable":
        die(f"{run.path.name}: inputs changed while they were read, or cannot be read", 1)
    if left := _lacking(seen["rows"]):
        print("kai: findings may be missing from the template: " + "; ".join(left), file=sys.stderr)
    if (labels := seen["rows"]["dispositions"])["state"] != "current":
        print("kai: the recorded decisions cannot be read, so every finding counts as undecided: "
              + labels["reason"], file=sys.stderr)
    # ASCII: PowerShell decodes what a program prints with the code page of the console.
    print_json(dispositions.template(run, _listed(seen, only or ("open", "expired"))["items"]), ascii=True)
    return 0


def cmd_evidence(a) -> int:
    runs, since = [], None
    if a.template:
        if a.more or a.since:
            die("--template takes one run")
        return _template(Run.resolve(a.run), a.only)
    if a.since:
        run, earlier = Run.resolve(a.run), Run.resolve(a.since)
        if a.more or run.path.resolve() == earlier.path.resolve():
            die("--since compares one run with one other run")
        if any(r.kind != "project" for r in (run, earlier)) or run.meta["project_name"] != earlier.meta["project_name"]:
            die(f"--since needs two project runs of the same board: {run.path.name} and {earlier.path.name} are not")
        since = _since(run, earlier)
    for run in {run.path: run for run in map(Run.resolve, (a.run, *a.more))}.values():
        if run.kind != "project":
            die(f"evidence needs project runs; {run.path.name} is a library run")
        seen = observe(run)
        runs.append({"run_id": run.path.name, "project": run.meta["project_name"], "consistency": seen["consistency"],
                     "assembly_layout": seen["assembly_layout"], "headline": headline(seen["rows"]),
                     "rows": seen["rows"], **({"since": since} if since else {}),
                     **(_listed(seen, a.only) if a.items or a.only else {})})
    moved = [f"{r['run_id']}: {r['consistency']}" for r in runs if r["consistency"] != "stable"]
    why = ["inputs changed while they were read, or cannot be read: " + ", ".join(moved)] if moved else []
    if since and since["state"] != "compared":
        why.append("not compared: " + since["reason"])
    print_json({"schema": SCHEMA, "runs": runs, **({"totals": _totals(runs)} if len(runs) > 1 else {}),
                **({"reason": "; ".join(why)} if why else {})})
    return 1 if why else 0
