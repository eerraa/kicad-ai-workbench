"""review/dispositions.json (kai.dispositions/1): a person's labels on findings that stay open.

An entry labels exactly one advisory finding, one item of the strict DRC or ERC or one cut land with one of CATEGORIES.
It stores in clear what it was given for: the subject (which finding) and the inputs (everything the finding rests on,
the declared assembly layout among them), with a hash of the whole entry. When any input differs the entry has expired:
the finding is reported again with the names of the changed inputs, and only a new entry can label it. Nothing
re-anchors an entry, there are no wildcards, and two equal findings need two entries.

A batch (kai.disposition-batch/1) is a file of such decisions, one row per finding. It is checked and recorded as a
whole, under the digest its preview printed.

Entries only label. DRC, the gate, `kai final`, acceptance and the release status never read this file.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from .core import die, entry_problem, inside_unlinked, now, path_hazard, print_json, read_json, write_json
from .run import Run, read_journal

SCHEMA = "kai.dispositions/1"
KINDS = ("advisory", "drc_item", "erc_item", "cut_land")
CATEGORIES = {"retained": "a real condition the owner keeps", "explained": "the context shows that it is no problem",
              "to-measure": "stays open until it is measured"}
STATES = ("open", "expired", *CATEGORIES)
CLOSED = ("retained", "explained")
BATCH_SCHEMA = "kai.disposition-batch/1"
_DECISION = ("category", "author", "reason")
_ROW = ("run", "id", "evidence_sha256", *_DECISION)
_SHOWN = ("text", "detail")  # these and `replaces` may stand beside them
_FIELDS = {"id", "kind", "subject", "inputs", "category", "reason", "author", "at", "sha256"}
NOTE = "a label only: DRC, gate, final and release status are unchanged"
# What identifies an item for a reader; the block's hash covers the rest of it.
_CLEAR = ("at", "start", "mid", "end", "center", "size", "width", "drill", "layer", "layers", "net", "name")


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode("utf-8", "surrogatepass")).hexdigest()


def _id(kind: str, subject: dict) -> str:
    return f"{kind}:{digest({'kind': kind, 'subject': subject})[:16]}"


def _hash(entry: dict) -> str:
    return digest({k: v for k, v in entry.items() if k != "sha256"})


def evidence_digest(item: dict) -> str:
    """Hash of what a label on this item, or this entry, was given for."""
    return digest({k: item[k] for k in ("subject", "inputs")})


# --------------------------------------------------------------------------
# inputs of the kinds
# --------------------------------------------------------------------------

def board_records(raw: bytes) -> dict:
    """{"sha256", "items": {uuid: record}, "refs", "nets", "outline"} of a .kicad_pcb: each item with a UUID as the
    file holds it. A record has the hash of the item's whole block (shape, flags, net, fill) and, for an item of a
    footprint, where that is. refs: {reference: footprint UUIDs}; nets: {name: hashes of its copper and of the
    footprints on it}; outline: hashes of everything on Edge.Cuts."""
    from .library import parse_sexpr
    items = {}

    def child(node, head):
        return next((c for c in node if isinstance(c, list) and c and c[0] == head), None)

    def visit(node, owner):
        uid = child(node, "uuid")
        here = owner
        if uid and len(uid) == 2 and isinstance(uid[1], str):
            rec = {"uuid": uid[1].lower(), "type": node[0], "sha256": digest(node),
                   **{c[0]: c[1:] for c in node if isinstance(c, list) and c and c[0] in _CLEAR}}
            if owner:
                rec["footprint"] = owner
            if twin := items.get(rec["uuid"]):  # a repeated UUID names every item that carries it
                rec["sha256"] = digest([twin["sha256"], rec["sha256"]])
            items[rec["uuid"]] = rec
            if node[0] == "footprint":
                here = {k: rec[k] for k in ("uuid", "at", "layer") if k in rec}
        for c in node:
            if isinstance(c, list) and c:
                visit(c, here)
    root, _ = parse_sexpr(raw.decode("utf-8", errors="replace"))
    nodes = [node for node in root if isinstance(node, list) and node]
    numbers = {n[1]: n[2] for n in nodes if n[0] == "net" and len(n) == 3}  # boards older than KiCad 10
    refs, nets, outline = defaultdict(list), defaultdict(set), []
    for node in nodes:
        visit(node, None)
        part = node[0] == "footprint"
        for c in [n for n in node if isinstance(n, list) and n] if part else [node]:
            if part and c[:2] == ["property", "Reference"] and len(c) > 2 and (uid := child(node, "uuid")):
                refs[c[2]].append(uid[1].lower())
            if child(c, "layer") == ["layer", "Edge.Cuts"]:
                outline.append(digest([c, child(node, "at") if part else None]))
            if c[0] != "net" and (net := child(c, "net")) and len(net) > 1:
                nets[net[2] if len(net) > 2 else numbers.get(net[1], net[1])].add(digest(node))
    return {"sha256": hashlib.sha256(raw).hexdigest(), "items": items, "refs": refs,
            "nets": {name: sorted(found) for name, found in nets.items()}, "outline": sorted(outline)}


def _objects(board: dict, uuids) -> list:
    """The items named by a finding; one the board file does not name is bound to the whole board instead."""
    return [board["items"].get(u) or {"uuid": u, "board_sha256": board["sha256"]}
            for u in sorted({(u or "").lower() for u in uuids})]


def _xy(pos) -> list | None:
    """[x, y] of a KiCad JSON position, or of the `at` of a board record; None when it is neither."""
    try:
        return [round(float(v), 4) for v in ((pos["x"], pos["y"]) if isinstance(pos, dict) else pos[:2])]
    except (KeyError, TypeError, ValueError):
        return None


def _places(*points) -> dict:
    """The first known place of a finding, and all of them in the order of its items."""
    known = [p for p in points if p]
    return {"position": known[0] if known else None, "positions": known}


def _where(witness: dict, objects: list, board: dict) -> list | None:
    """The centre of an advisory witness, else the place of the one object, or of its footprint."""
    if at := witness.get("at"):
        a, b = at[0].get("nearest") or (at[0]["bounds"][:2], at[0]["bounds"][2:])
        return [round((p + q) / 2, 4) for p, q in zip(a, b)]
    record = board["items"].get(objects[0], {}) if len(objects) == 1 else {}
    return _xy(record.get("footprint", record).get("at"))


# Findings of one part or net in the pinned analyze_pcb.py: what the rule reads there. PM-002 measures a part's
# courtyard to the outline, CC-002 the track widths of a net, TV-001 a part's pad and the vias and zones of its net.
_RESTS_ON = {"PM-002": ("objects", "outline"), "CC-002": ("net",), "TV-001": ("objects", "net")}
# Fields that number a finding or a net anew when something else changes; the net's name is there too.
_VOLATILE = ("finding_id", "detection_id", "net_number")


def _anchor(finding: dict, board: dict) -> tuple[dict, list]:
    """(what an analyzer finding is about, footprint UUID when its one part is unique on the board): up to two parts,
    the net it names (the first: a plane before the signals that cross it), its check and side. No measured value is
    in it, so a changed one expires a label instead of making another finding."""
    def names(one, many):
        value = finding.get(many)
        return ([finding[one]] if isinstance(finding.get(one), str) and finding[one] else
                [v for v in value if isinstance(v, str)] if isinstance(value, list) else [])
    parts = sorted(set(names("component", "components")))
    uuids = [board["refs"].get(p, []) for p in parts]
    return ({"parts": [u[0] if len(u) == 1 else p for u, p in zip(uuids, parts)] if len(parts) < 3 else None,
             "net": next(iter(names("net", "nets")), None),
             **{k: finding[k] for k in ("check", "side") if isinstance(finding.get(k), str)}},
            uuids[0] if len(uuids) == 1 and len(uuids[0]) == 1 else [])


def advisory_item(record: dict, analyzer: tuple, files: dict, board: dict) -> dict:
    """A finding of the pinned analyzer, or of kai alone (advisory.py record without `finding`).

    One without judged objects rests on what its rule is known to read (_RESTS_ON), else on the files its script
    read: the board, or the schematic. Findings of the cross analysis and of an analyzer kai has not examined rest on
    every work file. analyzer: (its SHA-256, whether kai has examined it)."""
    finding, objects = record.get("finding"), record["objects"]
    label, source = record.get("label", "confirmed"), record.get("source", "kai")
    severity = (finding or {}).get("severity")
    inputs = {"rule": record["rule"], "label": label, "analyzer_sha256": analyzer[0] if finding else None,
              "finding_sha256": digest({k: v for k, v in finding.items() if k not in _VOLATILE} if finding else
                                       {k: record[k] for k in ("reason", "witness")}),
              "project_sha256": files["project"], "rules_sha256": files["rules"]}
    if objects:
        subject = {"rule": record["rule"], "objects": objects}
        inputs["objects"] = _objects(board, objects)
    else:
        about, objects = _anchor(finding, board)
        subject = {"rule": record["rule"], "source": source, **about}
        known = {"objects": _objects(board, objects), "outline": board["outline"],
                 "net": board["nets"].get(about["net"])}
        rests = _RESTS_ON.get(record["rule"], ()) if source == "pcb" and analyzer[1] else ()
        if rests and all(known[k] for k in rests):
            inputs.update({k: known[k] for k in rests})
        elif analyzer[1] and source in ("pcb", "schematic"):
            inputs["board" if source == "pcb" else "schematic"] = {
                p: h for p, h in files["work"].items() if p.endswith(f".kicad_{source[:3]}")}
        else:
            inputs["work_files"] = files["work"]
    text = finding.get("summary", "") if finding else (
        f"{', '.join(record['refs']) or record['net']}, {record['reason']}")
    return {"kind": "advisory", "subject": subject, "inputs": inputs, "text": f"{record['rule']} {label}: {text}",
            "show": {"source": "advisory", "found_by": source, "rule": record["rule"], "label": label,
                     "reason": record["reason"], "severity": severity if isinstance(severity, str) else None,
                     "objects": objects, **_places(_where(record["witness"], objects, board))}}


def drc_item(violation: dict, strict: dict, manifest: dict, kicad_version: str | None, files: dict,
             board: dict) -> dict:
    """A violation of the current strict DRC. Its description is an input: it carries the measured value. One that
    names no item rests on every file."""
    uuids = [i.get("uuid") for i in violation["items"]]
    subject = {"type": violation["type"], "items": sorted((u or "").lower() for u in uuids)}
    inputs = {"severity": violation.get("severity"), "description": violation["description"],
              "positions": sorted(([i.get("uuid") or "", i.get("pos")] for i in violation["items"]), key=str),
              "raised": strict["raised"], "kicad_version": kicad_version, "project_sha256": files["project"],
              "rules_sha256": files["rules"], "objects": _objects(board, uuids)}
    if not uuids:
        inputs["work_files"] = files["work"]
    if violation["type"].startswith("lib_"):
        inputs["libraries"] = manifest["libraries"]
    if violation in strict.get("parity", ()):
        inputs["schematic"] = {p: h for p, h in manifest["files"].items() if p.endswith(".kicad_sch")}
    names = ", ".join(i.get("description", "") for i in violation["items"])
    return {"kind": "drc_item", "subject": subject, "inputs": inputs,
            "text": f"{violation['type']}: {names or violation['description']}",
            "show": _shown("drc_strict", violation)}


def _shown(source: str, violation: dict) -> dict:
    items = violation["items"]
    return {"source": source, "rule": violation["type"], "label": None, "reason": violation["description"],
            "severity": violation.get("severity"), "objects": [i["uuid"].lower() for i in items if i.get("uuid")],
            **_places(*(_xy(i.get("pos")) for i in items))}


# ERC checks about the drawn item itself: its sheet file is all of the schematic they rest on. Others follow nets.
_ERC_OF_LIBRARY = {"footprint_filter", "footprint_link_issues", "lib_symbol_issues", "lib_symbol_mismatch",
                   "simulation_model_issue"}
_ERC_ON_SHEET = _ERC_OF_LIBRARY | {"endpoint_off_grid", "four_way_junction", "single_global_label"}


def erc_item(violation: dict, sheet: dict, strict: dict, manifest: dict, files: dict, sheets: dict) -> dict:
    """A violation of the current strict ERC, from the saved raw report. sheets: {path: text} of the sheet files. It
    rests on every sheet, or for a check of the drawn item on the files that hold its items when all are found."""
    uuids = sorted((i.get("uuid") or "").lower() for i in violation["items"])
    drawn = {p: h for p, h in manifest["files"].items() if p.endswith(".kicad_sch")}
    if violation["type"] in _ERC_ON_SHEET and uuids and all(u and any(u in t for t in sheets.values()) for u in uuids):
        drawn = {p: h for p, h in drawn.items() if any(u in sheets.get(p, "") for u in uuids)}
    inputs = {"severity": violation.get("severity"), "description": violation.get("description", ""),
              "positions": sorted(([i.get("uuid") or "", i.get("pos")] for i in violation["items"]), key=str),
              "raised": strict["strict_raised_rules"], "kicad_version": strict["kicad_version"],
              "project_sha256": files["project"], "schematic": drawn}
    if violation["type"] in _ERC_OF_LIBRARY:
        inputs["libraries"] = manifest["libraries"]
        inputs["library_files"] = {p: h for p, h in manifest["files"].items()
                                   if not p.endswith((".kicad_sch", ".kicad_pro"))}
    names = ", ".join(i.get("description", "") for i in violation["items"])
    return {"kind": "erc_item", "inputs": inputs,
            "subject": {"type": violation["type"], "sheet": sheet.get("uuid_path") or sheet.get("path", ""),
                        "items": uuids},
            "text": f"{violation['type']}: {names or inputs['description']} on sheet {sheet.get('path', '')}",
            "show": {**_shown("erc_strict", {**violation, "description": inputs["description"]}),
                     "sheet": sheet.get("path", "")}}


def cut_land_item(facts: dict, fp: dict, pad: dict, land: dict, minimums: dict, files: dict, text: str) -> dict:
    """A pad land the board edge or a foreign hole cuts, from the facts' pads[].land. An edge cut rests on the whole
    outline: facts do not say which part of Edge.Cuts passes the pad."""
    inputs = {"check": "cut_land/1", "fpid": fp["fpid"],
              "footprint": {"uuid": fp["id"], "at": [*fp["pos"], fp["rot"]], "layer": fp["layer"]},
              "pad_geometry": pad["geometry"], "at": [*pad["pos"], pad["angle"]], "net": pad["net"],
              "outline_sha1": facts["outline_sha1"] if land["edge_lost_mm2"] else None,
              "cutters": sorted(({k: c[k] for k in ("id", "pos", "size")} for c in land["cutters"] if not c["plated"]),
                                key=lambda c: c["id"]),
              "nominal_mm2": land["nominal_mm2"], "retained_mm2": land["retained_mm2"],
              "lost_sha256": digest(land["lost"]), "pieces": [bool(f["contacts"]) for f in land["fragments"]],
              "minimums": minimums,
              "rules_sha256": files["rules"], "kicad_version": facts["kicad_version"],
              "tolerance_mm": facts["land_tolerance"]}
    return {"kind": "cut_land", "subject": {"pad": pad["id"], "layer": land["layer"]}, "inputs": inputs, "text": text,
            "show": {"source": "lands", "rule": "cut_land", "label": None, "severity": None, "objects": [pad["id"]],
                     "reason": f"{land['retained_mm2']:g} of {land['nominal_mm2']:g} mm2 left",
                     **_places(_xy(pad["pos"]))}}


# --------------------------------------------------------------------------
# the file
# --------------------------------------------------------------------------

def numbered(items: list[dict]) -> list[dict]:
    """The items with their id. Equal findings are told apart by a count, ordered by what they say themselves first: a
    change of the files they all rest on must not show the label of one at another."""
    def order(item):
        given = item["inputs"]
        return (given.get("description") or item["text"], str(given.get("positions")),
                str(given.get("finding_sha256")), digest(given))
    groups = defaultdict(list)
    for item in items:
        groups[_id(item["kind"], item["subject"])].append(item)
    out = []
    for group in groups.values():
        for n, item in enumerate(sorted(group, key=order), 1):
            subject = {**item["subject"], "occurrence": n}
            out.append({**item, "subject": subject, "id": _id(item["kind"], subject)})
    return out


def load(run: Run) -> dict:
    """{id: entry}; ValueError when the file is not exactly what kai wrote: an edited entry is no label."""
    path = run.path / "review" / "dispositions.json"
    if not inside_unlinked(path, run.path) or entry_problem(path):
        raise ValueError("review/dispositions.json is reached through a link, or is no plain file")
    try:
        return _entries(path)
    except RecursionError as exc:
        raise ValueError("review/dispositions.json is nested too deeply") from exc


def _entries(path) -> dict:
    data = read_json(path, {"schema": SCHEMA, "entries": []})
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("entries"), list):
        raise ValueError(f"review/dispositions.json is not {SCHEMA}")
    out = {}
    for n, e in enumerate(data["entries"]):
        if (not isinstance(e, dict) or set(e) != _FIELDS or e["kind"] not in KINDS
                or not isinstance(e["subject"], dict) or not isinstance(e["inputs"], dict)
                or not all(isinstance(e[k], str) and e[k].strip() for k in ("category", "reason", "author", "at"))
                or e["category"] not in CATEGORIES or e["id"] != _id(e["kind"], e["subject"]) or e["id"] in out
                or e["sha256"] != _hash(e)):
            raise ValueError(f"review/dispositions.json entry {n + 1} is malformed, repeated or edited by hand")
        out[e["id"]] = e
    return out


def labelled(items: list[dict], entries: dict) -> list[dict]:
    """Rows {id, evidence_sha256, text, state, source, rule, label, ...} of numbered items. state: open,
    the category of the label, or expired with the names of the changed inputs."""
    rows = []
    for item in items:
        row = {"id": item["id"], "evidence_sha256": evidence_digest(item), "text": item["text"], "state": "open",
               **item["show"]}
        entry = entries.get(item["id"])
        if entry:
            old, new = entry["inputs"], item["inputs"]
            changed = sorted(k for k in set(old) | set(new) if k not in old or k not in new
                             or digest(old[k]) != digest(new[k]))
            row.update(state="expired" if changed else entry["category"],
                       disposition={k: entry[k] for k in ("category", "reason", "author", "at")})
            if changed:
                row["changed_inputs"] = changed
        rows.append(row)
    return rows


def _observed(run: Run) -> tuple[dict, dict]:
    """(entries, stable observation) a label can be recorded on."""
    from .evidence import observe
    try:
        entries = load(run)
    except ValueError as exc:
        die(str(exc))
    seen = observe(run)
    if seen["consistency"] == "unreadable":
        die(f"the inputs of the checks cannot be read ({seen['rows']['drc']['reason']})")
    if seen["consistency"] != "stable":
        die("work or its evidence changed while it was read; try again")
    return entries, seen


def _unknown(seen: dict, id_: str) -> str:
    kind = id_.partition(":")[0]
    states = ", ".join(f"{name} {row['state']}" for name, row in seen["rows"].items() if row.get("kind") == kind)
    return f"no current finding has the id {id_}" + (f" ({states})" if states else "")


def _entry(item: dict, category: str, reason: str, author: str) -> dict:
    entry = {"id": item["id"], "kind": item["kind"], "subject": item["subject"], "inputs": item["inputs"],
             "category": category, "reason": reason, "author": author, "at": now()}
    return {**entry, "sha256": _hash(entry)}


def _save(run: Run, entries: dict) -> str:
    path = run.path / "review" / "dispositions.json"
    write_json(path, {"schema": SCHEMA, "entries": list(entries.values())})
    return str(path)


def _journal(run: Run, entry: dict) -> None:
    run.journal("disposition", **{k: entry[k] for k in ("id", "kind", "category", "reason", "author")},
                entry_sha256=entry["sha256"])


def cmd_disposition(a) -> int:
    """Label one finding that `kai evidence --items` shows for the current board; the user decides, kai only records."""
    run = Run.resolve(a.run)
    if a.batch is not None:
        return _batch(a, run)
    if a.record is not None:
        die("--record needs --batch")
    reason, author = a.reason.strip(), a.author.strip()
    if not reason or not author:
        die("--reason and --author must not be empty")
    entries, seen = _observed(run)
    item = next((i for i in seen["found"] if i["id"] == a.id), None)
    if item is None:
        die(f"{_unknown(seen, a.id)}: see kai evidence {run.path.name} --items")
    entry = _entry(item, a.category, reason, author)
    file = _save(run, {**entries, entry["id"]: entry})
    _journal(run, entry)
    print_json({"id": entry["id"], "text": item["text"], "category": a.category, "replaced": entry["id"] in entries,
                "file": file, "note": NOTE})
    return 0


# --------------------------------------------------------------------------
# batch
# --------------------------------------------------------------------------

def _shown_in_row(text: str, show: dict) -> dict:
    """{text, detail}: findings with equal text differ in what was measured or in the place of one of their items."""
    parts = [show["reason"]] if show["reason"] and show["reason"] not in text else []
    if show["positions"]:
        parts.append("at " + " and ".join("({:.10g}, {:.10g})".format(*p) for p in show["positions"]) + " mm")
    return {"text": text, "detail": ", ".join(parts)}


def template(run: Run, rows: list[dict]) -> dict:
    """The batch document for these labelled rows, every decision left empty."""
    return {"schema": BATCH_SCHEMA, "rows": [
        {"run": run.path.name, "id": r["id"], "evidence_sha256": r["evidence_sha256"], **_shown_in_row(r["text"], r),
         **dict.fromkeys(_DECISION, "")} for r in rows if r["id"]]}


def _rows(document) -> list:
    if (not isinstance(document, dict) or set(document) != {"schema", "rows"} or document["schema"] != BATCH_SCHEMA
            or not isinstance(document["rows"], list) or not document["rows"]):
        raise ValueError(f'expected {{"schema": "{BATCH_SCHEMA}", "rows": [...]}} with at least one row')
    json.dumps(document, ensure_ascii=False).encode("utf-8")  # an escaped lone surrogate could not be saved
    return document["rows"]


def _judge(run: Run, rows: list, entries: dict, seen: dict) -> tuple[list, list]:
    """([(item, new entry or None when this decision is recorded already, recorded entry or None)], rows in error)"""
    found = {i["id"]: i for i in seen["found"]}
    times = Counter(r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str))
    plan, errors = [], []
    for n, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            errors.append({"row": n, "id": None, "reason": "not an object"})
            continue
        why, shown = [], {}
        if unknown := sorted(set(row) - {*_ROW, *_SHOWN, "replaces"}):
            why.append("unknown keys: " + ", ".join(unknown))
        if lacking := [k for k in _ROW if k not in row]:
            why.append("missing keys: " + ", ".join(lacking))
        why += [f"{k} must be text" for k, v in row.items() if not isinstance(v, str) and k not in unknown]
        if not why:
            item, old = found.get(row["id"]), entries.get(row["id"])
            given = {k: row[k].strip() for k in _DECISION}
            if row["run"] != run.path.name:
                why.append(f"the row is for run {row['run']}, not {run.path.name}")
            if times[row["id"]] > 1:
                why.append(f"the id is in the file {times[row['id']]} times")
            if given["category"] not in CATEGORIES:
                why.append("category must be one of " + ", ".join(CATEGORIES))
            why += [f"{k} is empty" for k in ("author", "reason") if not given[k]]
            if item is None:
                why.append(_unknown(seen, row["id"]))
            elif evidence_digest(item) != row["evidence_sha256"]:
                why.append("stale evidence_sha256: the finding rests on other evidence now, so it needs a new look")
            else:
                why += [f"{k} is not that of this finding: the row has {row[k]!r}, the finding {v!r}"
                        for k, v in _shown_in_row(item["text"], item["show"]).items() if row.get(k, v) != v]
                same = old and evidence_digest(old) == row["evidence_sha256"] and all(
                    old[k] == v for k, v in given.items())
                if old and not same and row.get("replaces") != old["sha256"]:
                    shown = {"recorded": _brief(old)}
                    why.append(f'another decision is recorded: if the new one replaces it, add "replaces": '
                               f'"{old["sha256"]}" to the row')
                elif not old and "replaces" in row:
                    why.append("no decision is recorded that it could replace")
                if not why:
                    plan.append((item, None if same else _entry(item, **given), old))
        if why:
            errors.append({"row": n, "id": row.get("id"), "reason": "; ".join(why), **shown})
    return plan, errors


def _brief(entry: dict) -> dict:
    return {k: entry[k] for k in ("category", "reason", "author", "at", "sha256")}


def _batch(a, run: Run) -> int:
    """Preview the decisions of a file (writes nothing), or record them all when a.record is the preview's digest. A
    relative path that the current directory does not have is one of the run."""
    from .jobs import load_document
    if any(v is not None for v in (a.id, a.category, a.reason, a.author)):
        die("--batch takes every finding and its decision from the file: leave out ID, --as, --reason and --author")
    file = a.batch
    if file != "-" and not path_hazard(file) and not Path(file).exists():
        file = str(run.path / file)
    try:
        rows = load_document(file, _rows)
    except FileNotFoundError:
        die(f"--batch {a.batch}: no such file in the current directory or in the run")
    except UnicodeDecodeError:
        die(f"--batch {a.batch}: the file is not UTF-8 (Windows PowerShell 5.1: Set-Content -Encoding utf8)")
    except (OSError, ValueError) as exc:
        die(f"--batch {a.batch}: {exc}")
    entries, seen = _observed(run)
    plan, errors = _judge(run, rows, entries, seen)
    if errors:
        print_json({"error": f"{len(errors)} of {len(rows)} rows refused, nothing was recorded", "errors": errors,
                    "next": f"correct these rows and preview again; kai evidence {run.path.name} --template prints "
                            "the current ones"})
        return 2
    sha, fresh = digest(rows), {new["id"]: new for _, new, _ in plan if new}
    if a.record not in (None, sha):
        die("--record is not the batch_sha256 of this file: preview it without --record, then record what it shows")
    out = {"run": run.path.name, "batch_sha256": sha, "recorded": 0}
    if a.record is not None:
        try:
            events = read_journal(run.path)
        except OSError as exc:
            die(f"journal.jsonl cannot be read, so nothing was recorded: {exc}")
        merged = {**entries, **fresh}
        if fresh:
            out["file"] = _save(run, merged)
        # The journal is written after the labels: a retry adds what an interrupted recording left out.
        last = {e.get("id"): e for e in events if e.get("event") == "disposition"}
        for entry in (merged[item["id"]] for item, _, _ in plan):
            known = last.get(entry["id"], {})
            if any(known.get(k) != entry[k] for k in _DECISION) or known.get(
                    "entry_sha256", entry["sha256"]) != entry["sha256"]:
                _journal(run, entry)
                if entry["id"] not in fresh:
                    out["journal_completed"] = out.get("journal_completed", 0) + 1
        out["recorded"] = len(fresh)
    receipts = []
    for item, new, old in plan:
        entry = new or old
        row = {"id": item["id"], "action": "already recorded" if not new else "replaced" if old else "new"}
        if a.record is None:
            row.update(_shown_in_row(item["text"], item["show"]), **{k: entry[k] for k in _DECISION})
        if a.record is not None or not new:
            row["entry_sha256"] = entry["sha256"]
        if new and old:
            row["replaces"] = _brief(old)
        receipts.append(row)
    out.update(counts=dict(Counter(r["action"] for r in receipts)), rows=receipts)
    if not fresh:
        out["note"] = "nothing to record: every row is recorded already"
    else:
        out["note"] = NOTE
        if a.record is None:
            out["next"] = f'kai disposition {run.path.name} --batch "{a.batch}" --record {sha}'
    print_json(out)
    return 0
