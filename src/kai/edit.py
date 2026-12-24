"""Manual edits through scratch copies (prepare/check/apply) and placement specs."""
from __future__ import annotations

import contextlib
import json
import math
import os
import re
from collections import Counter
from pathlib import Path

from .core import (KICAD_CLI, KICAD_PY, LABEL_RE, OPS, copy_file, die, entry_problem, fresh_output, give_result,
                   inside_unlinked, last_json, now, path_hazard, print_json, read_json, remove_tree, run_cmd,
                   sha256_file, visible, write_bytes, write_json)
from .run import Run, _iter_tree, _sheet_refs
from .board import (UNCLASSIFIED, board_facts, copper_items, critical_classified, critical_set, item_label,
                    pad_net_changes, pair_footprints)
from .board_findings import pads_outside
from .rules import ignoring_rules
from .routing import _mirror_project
from .history import _atomic_copy, _remove_empty_dirs, snapshot_layout, snapshot_sidecar
from .acceptance import acceptance_gate


# --------------------------------------------------------------------------
# manual edits: scratch copy -> check against work/ -> apply with snapshot
# --------------------------------------------------------------------------

EDIT_MARKER = "kai-edit.json"
# Layout of reports/edit-<label>.json. 2: `pad_net_changed` names each pad of a repeated or blank number, has
# `renumbered` and `uncertain`, and `old` and `new` of `pins_reconnected` can be lists. Older reports state no schema.
REPORT_SCHEMA = "kai.edit-report/2"
STRICT_SHOWN = 10  # strict findings of one list in the summary
EDIT_IGNORE_SUFFIX = (".kicad_prl",)  # per-user view state, rewritten whenever KiCad opens a project
# Labels are case-insensitive: Windows maps E1 and e1 to one copy folder and report, so
# "applied once" compares them case-folded.
WIN_DEVICE_RE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", re.IGNORECASE)


def _edit_root(run: Run, label: str) -> Path:
    if not LABEL_RE.fullmatch(label):
        die(f"label must match {LABEL_RE.pattern}: {label!r}")
    if WIN_DEVICE_RE.fullmatch(label):
        die(f"label is a reserved Windows device name: {label!r}")
    root = run.path / "scratch" / "edit" / label  # run.path is already resolved
    real = root.resolve()
    if os.path.normcase(str(real)) != os.path.normcase(str(root)):
        die(f"edit copy {root} resolves to {real}: scratch/ and scratch/edit/ must be plain folders "
            "inside the run (no links/junctions)")
    return root


def tree_files(base: Path, rels: list) -> dict:
    """work-root-relative posix path -> file for the copied project dirs under base.

    Symlinks and junctions are refused (os.walk follows junctions on Windows), as is any
    file that does not resolve to a path under base.
    """
    broot, out = base.resolve(), {}
    for rel in rels:
        if not (base / rel).exists():
            continue
        links = []  # _iter_tree skips links and junctions instead of yielding them
        for p in _iter_tree(base / rel, frozenset({"datasheets"}), EDIT_IGNORE_SUFFIX, skipped=links):
            r = p.relative_to(base)
            chain = [base.joinpath(*r.parts[:i]) for i in range(1, len(r.parts) + 1)]
            if any(q.is_symlink() or q.is_junction() for q in chain) or not p.resolve().is_relative_to(broot):
                die(f"links/junctions are not allowed in project trees: {p}")
            out[r.as_posix()] = p
        if links:
            die(f"links/junctions are not allowed in project trees: {links[0]}")
    return out


def tree_hashes(files: dict) -> dict:
    return {r: sha256_file(p) for r, p in sorted(files.items())}


def project_file_diff(work: dict, copy: dict) -> dict:
    """Compare two {work-relative path: sha256} maps."""
    return {"changed": sorted(r for r in copy if r in work and copy[r] != work[r]),
            "added": sorted(set(copy) - set(work)),
            "missing_in_copy": sorted(set(work) - set(copy))}


def _rot_delta(a: float, b: float) -> float:
    return abs((b - a + 180.0) % 360.0 - 180.0)


def edit_changes(base: dict, new: dict) -> dict:
    """What changed between two board-facts dicts (work -> edited copy)."""
    pairs, added, removed = pair_footprints(base, new)
    fps = {"moved": [], "added": added, "removed": removed, "fpid_changed": [], "value_changed": [],
           "pad_net_changed": []}
    place = lambda f: {"pos": f["pos"], "rot": f["rot"], "layer": f["layer"]}  # noqa: E731
    for who, b, n in pairs:
        flags = {"moved": math.dist(b["pos"], n["pos"]) > 1e-4, "rotated": _rot_delta(b["rot"], n["rot"]) > 1e-3,
                 "flipped": b["layer"] != n["layer"]}
        if any(flags.values()):
            fps["moved"].append({**who, **flags, "before": place(b), "after": place(n)})
        for k in ("fpid", "value"):
            if b[k] != n[k]:
                fps[f"{k}_changed"].append({**who, "before": b[k], "after": n[k]})
        if diff := pad_net_changes(b["pads"], n["pads"]):
            fps["pad_net_changed"].append({**who, **diff})
    # a refill (new fill hash) is not a new zone
    zsig = lambda z: json.dumps({k: v for k, v in z.items() if k != "fill"}, sort_keys=True)  # noqa: E731
    bz = {zsig(z): z for z in base["zones"]}
    nz = {zsig(z): z for z in new["zones"]}
    bzc, nzc = Counter(map(zsig, base["zones"])), Counter(map(zsig, new["zones"]))
    zones = {"added": [nz[s] for s in sorted((nzc - bzc).elements())],
             "removed": [bz[s] for s in sorted((bzc - nzc).elements())]}
    bc, nc = (copper_items(facts, via_form=True) for facts in (base, new))
    copper = {}
    for net in sorted(set(bc) | set(nc), key=str):
        added, removed = len(nc.get(net, set()) - bc.get(net, set())), len(bc.get(net, set()) - nc.get(net, set()))
        if added or removed:
            copper[net] = {"added": added, "removed": removed}
    return {"footprints": fps, "zones": zones, "copper": copper,
            "nets": {"added": sorted(set(new["nets"]) - set(base["nets"])),
                     "removed": sorted(set(base["nets"]) - set(new["nets"]))}}


def _erc_brief(erc: dict) -> dict:
    return {"errors": erc["by_severity"].get("error", 0), "warnings": erc["by_severity"].get("warning", 0),
            "by_type": dict(sorted(erc.get("by_type", {}).items())),
            "errors_by_type": {t.split(":", 1)[1]: n for t, n in sorted(erc["by_type"].items())
                               if t.startswith("error:")}}


def _erc_regressions(work_erc: dict, copy_erc: dict) -> list[str]:
    reasons = []
    if copy_erc["errors"] > work_erc["errors"]:
        reasons.append(f"ERC errors {work_erc['errors']} -> {copy_erc['errors']}")
    worse = sorted(t for t, n in copy_erc["errors_by_type"].items()
                   if n > work_erc["errors_by_type"].get(t, 0))
    if worse:
        reasons.append(f"ERC error types increased: {worse}")
    return reasons


def _erc_strict_regressions(work_erc: dict, copy_erc: dict) -> list[str]:
    reasons = _erc_regressions(work_erc, copy_erc)
    if copy_erc["warnings"] > work_erc["warnings"]:
        reasons.append(f"ERC warnings {work_erc['warnings']} -> {copy_erc['warnings']}")
    w_types = work_erc.get("by_type") or {}
    c_types = copy_erc.get("by_type") or {}
    worse_all = sorted(t for t, n in c_types.items() if n > w_types.get(t, 0))
    if worse_all:
        reasons.append(f"ERC violation types increased: {worse_all}")
    return list(dict.fromkeys(reasons))


def _confine_sheets(base_root: Path, sch: Path, allowed_dirs: list[str], side: str) -> list[str]:
    """Ensure `sch` and every referenced subsheet exist as plain files inside `base_root/<copied_dir>`."""
    allowed_roots = [base_root / rel for rel in allowed_dirs]
    sheets = [sch, *_sheet_refs(sch.parent, sch, set(), base_root)]
    bad: list[str] = []
    for s in dict.fromkeys(sheets):
        if path_hazard(str(s)) or not inside_unlinked(s, base_root) or not s.is_file():
            bad.append(str(s))
            continue
        if not any(inside_unlinked(s, ar) for ar in allowed_roots):
            bad.append(f"{s} (outside copied_dirs {allowed_dirs})")
    if bad:
        return [f"{side} schematic references missing or unconfined sheet(s): {', '.join(bad[:5])}"]
    return []


def schematic_edit_check(run: Run, root: Path, out: Path) -> tuple[dict, dict, list[str]]:
    """Run ERC and connectivity netlist diff on a staged schematic edit copy vs work/."""
    from .schematic import diff_netlists, parse_netlist, summarize_violation_report
    pf = run.project_files("work")
    csch = root / pf["sch"].relative_to(run.tree("work"))
    out.mkdir(parents=True, exist_ok=True)
    blocking: list[str] = []

    erc_briefs: dict[str, dict] = {}
    netlist_paths: dict[str, Path | None] = {"work": None, "copy": None}
    sides: list[tuple[str, Path]] = [("copy", csch)]
    if pf["sch"].exists():
        sides.insert(0, ("work", pf["sch"]))
    else:
        erc_briefs["work"] = {"errors": 0, "warnings": 0, "by_type": {}, "errors_by_type": {}}

    for side, sch in sides:
        raw_erc = fresh_output(out / f"erc-{side}.raw.json", run.path)
        rc, _so, err, _ = run_cmd(
            [KICAD_CLI, "sch", "erc", "--format", "json", "--severity-all", "--severity-exclusions",
             "--units", "mm", "--output", raw_erc, sch],
            timeout=600, log=out / f"erc-{side}.log",
        )
        if rc != 0 or not raw_erc.is_file():
            blocking.append(f"schematic ERC failed on {side} (rc={rc}): {err.strip()[:200]}")
            return {}, {}, blocking
        erc_briefs[side] = _erc_brief(summarize_violation_report(read_json(raw_erc), "erc"))

        xml_out = fresh_output(out / f"netlist-{side}.xml", run.path)
        rc_nl, _so_nl, err_nl, _ = run_cmd(
            [KICAD_CLI, "sch", "export", "netlist", "--format", "kicadxml", "--output", xml_out, sch],
            timeout=600, log=out / f"netlist-{side}.log",
        )
        if rc_nl != 0 or not xml_out.is_file():
            blocking.append(f"schematic netlist export failed on {side} (rc={rc_nl}): {err_nl.strip()[:200]}")
            return {}, {}, blocking
        netlist_paths[side] = xml_out

    erc_rep = {"work": erc_briefs["work"], "copy": erc_briefs["copy"],
               "regressions": _erc_regressions(erc_briefs["work"], erc_briefs["copy"]),
               "strict_regressions": _erc_strict_regressions(erc_briefs["work"], erc_briefs["copy"])}
    old_nl = parse_netlist(netlist_paths["work"]) if netlist_paths["work"] is not None else None
    diff = diff_netlists(old_nl, parse_netlist(netlist_paths["copy"]))
    diff_path = out / "schematic-diff.json"
    write_json(diff_path, diff)
    diff_rep = {**diff, "report": str(diff_path)}
    return erc_rep, diff_rep, blocking


def _drc_brief(drc: dict) -> dict:
    return {"errors": drc["by_severity"].get("error", 0), "warnings": drc["by_severity"].get("warning", 0),
            "errors_by_type": {t.split(":", 1)[1]: n for t, n in sorted(drc["by_type"].items())
                               if t.startswith("error:")},
            "unconnected": drc["unconnected_count"], "parity": drc["parity_count"]}


def _refuse_applied(run: Run, label: str) -> None:
    cand = f"manual:{label}"
    if any(e["candidate"].casefold() == cand.casefold() for e in run.meta["accepted"]):
        die(f"{cand} was already applied (labels are case-insensitive); use a new label")


def edit_prepare(run: Run, label: str, force: bool = False) -> dict:
    root = _edit_root(run, label)
    _refuse_applied(run, label)
    if root.exists():
        if not force:
            die(f"edit copy already exists: {root} (`--force` discards it and copies the current work/)")
        remove_tree(root, run.path)  # read-only files too; links inside removed as entries, never followed
    copy = _mirror_project(run, root)
    base = tree_hashes(tree_files(run.tree("work"), run.meta["copied_dirs"]))
    write_json(root / EDIT_MARKER, {"label": label, "prepared": now(), "base_sha256": base})
    return copy


def _stale_hint(run: Run, label: str) -> str:
    return (f"keep the copy {label}: `kai edit {run.path.name} <new label> --prepare` starts from the current work/; "
            "redo or rebase the edit there, --check and get approval again")


def apply_hint(run: Run, label: str, rep: dict) -> str:
    """The last line of every command that leaves a checked copy."""
    if rep["acceptance"]["blocking"]:
        return "the acceptance gate blocks this copy: kai edit --apply refuses it until the blockers are resolved"
    strict = " --strict" if (rep.get("strict") or {}).get("enabled") else ""
    return f"apply after the user's approval: kai edit {run.path.name} {label} --apply{strict} --reason \"...\""


def _work_changes_since_prepare(base: dict, now_hashes: dict) -> list:
    """Work files added, deleted or modified since the copy was prepared."""
    return sorted(r for r in set(base) | set(now_hashes) if base.get(r) != now_hashes.get(r))


def edit_check(run: Run, label: str, *, strict: bool = False, allow_open=()) -> dict:
    if allow_open and not strict:
        die("--allow-open requires --strict")
    root = _edit_root(run, label)
    _refuse_applied(run, label)
    marker = read_json(root / EDIT_MARKER)
    if not marker:
        die(f"no prepared edit copy at {root} (use `kai edit <run> {label} --prepare` or `kai place`)")
    rels = run.meta["copied_dirs"]
    work_h, copy_h = tree_hashes(tree_files(run.tree("work"), rels)), tree_hashes(tree_files(root, rels))
    files = project_file_diff(work_h, copy_h)
    rep = {"schema": REPORT_SCHEMA, "label": label, "at": now(), "copy": str(root), "prepared": marker["prepared"],
           "files": files, "copy_sha256": copy_h,
           "work_changed_since_prepare": _work_changes_since_prepare(marker["base_sha256"], work_h),
           "schematic_changed": any(r.endswith(".kicad_sch") for r in files["changed"] + files["added"])}
    pf = run.project_files("work")
    cpcb = root / pf["pcb"].relative_to(run.tree("work"))
    csch = root / pf["sch"].relative_to(run.tree("work"))
    out = run.reports / f"edit-{label}"
    def publish(blocking: list[str], *, route_findings=(), board_findings=(), diagnostics=None,
                strict_source: str | None = None) -> dict:
        if strict and strict_source is not None:
            rep["strict"] = {
                "enabled": True, "allow_open": sorted(set(allow_open)), "allowed_open": [],
                "reasons": [{"source": strict_source, "finding": b} for b in blocking],
                "copy_sha256": copy_h,
            }
        rep["acceptance"] = {"blocking": blocking, "route_findings": list(route_findings),
                             "board_findings": list(board_findings),
                             "diagnostics": {} if diagnostics is None else diagnostics}
        prior = read_json(run.reports / f"edit-{label}.json") or {}
        for made_by in ("place", "fillet", "script"):  # keep tool details of this same copy across re-checks
            if made_by in prior and prior.get("prepared") == marker["prepared"]:
                rep[made_by] = prior[made_by]
        write_json(run.reports / f"edit-{label}.json", rep)
        return rep

    conf_blocking: list[str] = []
    if pf["sch"].exists():
        conf_blocking.extend(_confine_sheets(run.tree("work"), pf["sch"], rels, "work"))
    if csch.exists():
        conf_blocking.extend(_confine_sheets(root, csch, rels, "staged"))
    if conf_blocking:
        return publish(conf_blocking, strict_source="schematic_confinement")

    if rep["schematic_changed"] and csch.exists():
        erc_rep, diff_rep, sch_blocking = schematic_edit_check(run, root, out)
        if erc_rep:
            rep["erc"] = erc_rep
        if diff_rep:
            rep["schematic_diff"] = diff_rep
        if sch_blocking:
            return publish(sch_blocking, strict_source="schematic")
    if pf["pcb"].exists() and cpcb.exists():
        wf = board_facts(pf["pcb"], out / "facts-work.json")
        cf = board_facts(cpcb, out / "facts-copy.json")
        rep["pcb"] = edit_changes(wf, cf)
        rep["pcb"]["critical_nets_copper_changed"] = (  # None: never classified
            sorted(critical_set(run) & set(rep["pcb"]["copper"])) if critical_classified(run) else None)
        gate = acceptance_gate(run, out, cand_pcb=cpcb, cand_root=root, base_facts=wf, cand_facts=cf,
                               **({"strict": True, "allow_open": allow_open} if strict else {}))
        rep["drc"] = {"work": _drc_brief(gate["base_ev"]["drc"]), "copy": _drc_brief(gate["cand_ev"]["drc"]),
                      "regressions": gate["regressions"],
                      "ignoring_custom_rules": ignoring_rules(
                          root / pf["pro"].relative_to(run.tree("work")).with_suffix(".kicad_dru"))}
        rep["pads_outside_outline"] = {"work": pads_outside(wf), "copy": pads_outside(cf)}
    else:
        gate = acceptance_gate(run, out, cand_pcb=None, cand_root=root,
                               **({"strict": True, "allow_open": allow_open} if strict else {}))  # project rules only
    strict_erc_blocking: list[str] = []
    if strict:
        strict_state = {**gate["strict"], "copy_sha256": copy_h}
        strict_reasons = list(strict_state.get("reasons") or [])
        for r in (rep.get("erc") or {}).get("strict_regressions", []):
            strict_reasons.append({"source": "erc", "finding": r})
            strict_erc_blocking.append(f"strict manual erc: {r}")
        strict_state["reasons"] = strict_reasons
        rep["strict"] = strict_state
    return publish([*strict_erc_blocking, *gate["blocking"]],
                   route_findings=gate["route_findings"], board_findings=gate["board_findings"],
                   diagnostics=gate["diagnostics"])


def _who(entry: dict) -> str:
    who = item_label(entry["ref"], entry["id"]) if "id" in entry else entry["ref"]
    return f"{who} at ({entry['pos'][0]:g},{entry['pos'][1]:g})" if "pos" in entry else who


def _pad_net_lines(entries: list) -> list[str]:
    def net(name):
        return "(no pad)" if name is None else name or "(no net)"
    lines = []
    for e in entries:
        lines += [f"  {_who(e)}.{u['pad']}: {', '.join(map(net, u['old'])) or net(None)} -> "
                  f"{', '.join(map(net, u['new'])) or net(None)}; which pad is not known ({u['why']})"
                  for u in e.get("uncertain", ())]
        lines += [f"  {_who(e)}.{pad}: {net(old)} -> {net(new)}" for pad, (old, new) in e["pads"].items()]
        for r in e.get("renumbered", ()):
            old, new = (number or "(unnumbered)" for number in r["number"])
            lines.append(f"  {_who(e)}.{item_label(old, r['id'])} is now {new}: {' -> '.join(map(net, r['net']))}")
    return lines


def _strict_lines(strict: dict) -> list[str]:
    """What the strict DRC of the copy finds, against work/ and against the unmodified copy (acceptance.strict_findings,
    since_start): at most STRICT_SHOWN findings of each list, the rest is in the report."""
    found, lines = strict["breakdown"], []
    counts = {k: sum(n.values()) for k, n in found["by_type"].items()}
    touched = sum(bool(r["changed"]) for r in found["recheck"])

    def line(row):
        changed, mm = row.get("changed", {}), row.get("measured_mm")
        what = ", ".join([row["check"]] + ([row["effect"]] if "effect" in row else []))
        what += f", {' -> '.join('?' if v is None else f'{v:g}' for v in mm)} mm" if mm else ""
        what += ", excluded before" if row.get("excluded_before") else ""
        return f"    {what}: " + (" / ".join(
            " ".join([item_label(i["description"], i["uuid"]), ", ".join(changed.get(i["uuid"], []))]).rstrip()
            for i in row["items"]) or "KiCad names no item")
    if counts["new"] or counts["recheck"] or counts["resolved"]:
        parts = [f"{counts['new']} new", f"{touched} known item{'s' * (touched != 1)} touched by this edit"]
        if rest := counts["recheck"] - touched:
            parts.append(f"{rest} known item{'s' * (rest != 1)} not proved unchanged")
        lines.append(f"strict DRC, ignored checks only, this edit against {strict['baseline']}: "
                     f"{counts['new'] + counts['recheck']} to review: {', '.join(parts)}; "
                     f"{counts['unchanged']} unchanged, {counts['resolved']} resolved")
        for kind in ("new", "recheck", "resolved"):
            if counts[kind]:
                lines.append(f"  {kind}: {found['by_type'][kind]}")
            if kind != "resolved":
                lines += map(line, found[kind][:STRICT_SHOWN])
                if (more := len(found[kind]) - STRICT_SHOWN) > 0:
                    lines.append(f"    ... {more} more in the report "
                                 f"(acceptance.diagnostics.strict_drc.breakdown.{kind})")
    if (s := strict["since_start"]) and (s["new_by_type"] or s["gone_by_type"]
                                         or s["unconnected_before"] != s["unconnected_now"]):
        left_out = f" except {s['not_compared']}" if "not_compared" in s else ""
        lines.append(f"strict DRC, all checks{left_out}, this copy since the run started, against "
                     f"{strict['since_start_baseline']}: new "
                     f"{s['new_by_type'] or '-'}, gone {s['gone_by_type'] or '-'}, unconnected "
                     f"{s['unconnected_before']} -> {s['unconnected_now']}"
                     + (" (other KiCad version)" if "kicad_versions" in s else ""))
    return lines


def _fmt_place(p: dict) -> str:
    return f"({p['pos'][0]:g},{p['pos'][1]:g}) {p['rot']:g}deg {p['layer']}"


def print_edit_summary(run: Run, rep: dict) -> None:
    f = rep["files"]
    lines = [f"edit {rep['label']}: copy {rep['copy']}",
             f"files changed: {f['changed'] or '-'}"]
    if f["added"]:
        lines.append(f"files added: {f['added']}")
    if f["missing_in_copy"]:
        lines.append(f"files missing in copy (apply refuses; restore them in the copy): {f['missing_in_copy']}")
    if rep["work_changed_since_prepare"]:
        lines.append(f"STALE: work changed since prepare: {rep['work_changed_since_prepare']}; "
                     + _stale_hint(run, rep["label"]))
    if rep["schematic_changed"]:
        lines.append("SCHEMATIC CHANGED: applying invalidates any hash-bound PASS gate; after apply follow "
                     f"`kai status {run.path.name} --next` to renew the checks, the review and the gate")
        if erc := rep.get("erc"):
            ew, ec = erc["work"], erc["copy"]
            lines.append(f"ERC work -> copy: errors {ew['errors']} -> {ec['errors']}, "
                         f"warnings {ew['warnings']} -> {ec['warnings']}")
            if erc.get("regressions"):
                lines.append(f"ERC regressions: {'; '.join(erc['regressions'])}")
        if sd := rep.get("schematic_diff"):
            lines.append(f"schematic diff vs work: components +{len(sd['components_added'])}/"
                         f"-{len(sd['components_removed'])}/~{len(sd['components_changed'])}, "
                         f"pins_reconnected={len(sd['pins_reconnected'])}")
    if "place" in rep:
        p = rep["place"]
        lines.append(f"placed {p['placed']} footprints from {p['spec']}; flipped: {p['flipped'] or '-'}")
        if p["locked_moved"]:
            lines.append(f"LOCKED footprints moved: {p['locked_moved']}")
    if "pcb" in rep:
        fp, pcb = rep["pcb"]["footprints"], rep["pcb"]
        lines.append(f"footprints moved/rotated/flipped: {len(fp['moved'])}")
        for m in fp["moved"][:40]:
            lines.append(f"  {_who(m)}: {_fmt_place(m['before'])} -> {_fmt_place(m['after'])}")
        for k in ("added", "removed", "fpid_changed", "value_changed", "pad_net_changed"):
            if fp[k]:
                lines.append(f"footprints {k}: {fp[k] if k in ('added', 'removed') else [_who(x) for x in fp[k]]}")
        pad_nets = _pad_net_lines(fp["pad_net_changed"])
        lines += pad_nets[:40]
        if len(pad_nets) > 40:
            lines.append(f"  ... {len(pad_nets) - 40} more in the report")
        added, removed = ([z for z in pcb["zones"][k] if not z["keepout"]] for k in ("added", "removed"))
        if added or removed:
            lines.append(f"zones: +{len(added)} -{len(removed)}")
        if pcb["copper"]:
            lines.append(f"copper changed on {len(pcb['copper'])} nets: "
                         + ", ".join(f"{n} +{c['added']}/-{c['removed']}" for n, c in list(pcb["copper"].items())[:20]))
        if pcb["critical_nets_copper_changed"]:
            lines.append(f"CRITICAL nets with copper changes: {pcb['critical_nets_copper_changed']}")
        elif pcb["critical_nets_copper_changed"] is None:
            lines.append(f"NOTICE: {UNCLASSIFIED}")
        if pcb["nets"]["added"] or pcb["nets"]["removed"]:
            lines.append(f"nets: +{pcb['nets']['added']} -{pcb['nets']['removed']}")
        w, c = rep["drc"]["work"], rep["drc"]["copy"]
        lines.append(f"DRC work -> copy: errors {w['errors']} -> {c['errors']}, warnings {w['warnings']} -> "
                     f"{c['warnings']}, unconnected {w['unconnected']} -> {c['unconnected']}, "
                     f"parity {w['parity']} -> {c['parity']}")
        worse = {t: f"{w['errors_by_type'].get(t, 0)} -> {n}" for t, n in c["errors_by_type"].items()
                 if n > w["errors_by_type"].get(t, 0)}
        if worse:
            lines.append(f"DRC error types increased: {worse}")
        if quiet := rep["drc"]["ignoring_custom_rules"]:
            lines.append(f"custom rules with severity ignore silence their checks, in strict DRC too: {quiet}")
        po = rep["pads_outside_outline"]
        lines.append(f"pads outside outline: {len(po['work'])} -> {len(po['copy'])}"
                     + (f" {po['copy'][:20]}" if po["copy"] else ""))
    gate = rep["acceptance"]
    diag = gate["diagnostics"]
    if diag.get("rules", {}).get("changed"):
        lines.append(f"project rule changes (not relaxations; review them): {diag['rules']['changed'][:20]}")
    if "hidden_by_type" in diag.get("rule_effect", {}):
        lines.append("rule files vs the original's, by effect on the copy board (strict DRC): "
                     f"{diag['rule_effect']['hidden_by_type'] or 'no violation hidden'}")
    if overrides := diag.get("rule_effect", {}).get("local_overrides", {}).get("changed"):
        lines.append(f"clearance overrides changed vs the original board (not relaxations; review them): "
                     f"{overrides[:20]}")
    if style_new := (diag.get("style") or {}).get("new_by_kind"):
        lines.append(f"routing style of the run profile, violations on added or changed copper: {style_new}")
    if "strict_drc" in diag:
        lines += _strict_lines(diag["strict_drc"])
    for source, n in (rep.get("strict") or {}).get("breakdown", {}).items():
        if any(n[k] for k in ("new", "recheck", "uncertain")):
            lines.append(f"--strict, {source} against work/: " + ", ".join(f"{count} {k}" for k, count in n.items()))
    if board := diag.get("board_changes"):
        areas, lands = board["rule_areas"], board["lands"]
        if board["outline_changed"]:
            lines.append("BOARD OUTLINE changed (Edge.Cuts, cutouts included)")
        for e in areas["changed"]:
            lines.append(f"rule area changed, nothing its own settings forbade is allowed now: {e['before']} -> "
                         f"{e['after'] or 'removed'}")
        for e in areas["relaxed"] + areas["changed"]:
            if e.get("name_lost"):
                lines.append(f"no {e['area']} any more: custom rules that name it (A.insideArea) stop applying there")
        for text in areas["added"]:
            lines.append(f"rule area added: {text}")
        for e in areas["removed_with_owner"]:
            lines.append(f"rule area gone with its component: {e['before']}")
        if any(lands.values()):
            lines.append("pad lands cut by the board edge or a non-plated hole: " + ", ".join(
                f"{len(lands[k])} {k}" for k in ("new", "worse", "unchanged", "repaired")))
        if board["unnumbered_cut"]:
            lines.append(f"unnumbered pads newly cut (information): {'; '.join(board['unnumbered_cut'])}")
        for e in lands["repaired"]:
            lines.append(f"  {e['text']}")
    if diag.get("arcs", {}).get("lost"):
        lines.append(f"arcs removed by this edit: {diag['arcs']['lost']}")
    if existing := (diag.get("route_policy", {}).get("crossings") or {}).get("existing"):
        lines.append(f"routing policy: {existing} existing crossing region(s) of sensitive groups (deviations, "
                     f"reported; details: {diag['route_policy']['report']})")
    for finding in gate["route_findings"]:
        lines.append(f"ROUTING POLICY (applying needs the user's explicit approval and records this): {finding}")
    excluded = excluded_findings(rep)
    for finding in gate.get("board_findings", ()):
        lines.append(f"{'EXCLUDED VIOLATION CHANGED' if finding in excluded else 'BOARD RESTRICTION OR PAD COPPER LOST'}"
                     f" (applying needs the user's explicit approval of each and records this): {finding}")
    for reason in gate["blocking"]:
        lines.append(f"BLOCKED (acceptance gate; approval does not override): {reason}")
    lines.append(f"report: {run.reports / ('edit-' + rep['label'] + '.json')}")
    print("\n".join(map(visible, lines)))


def edit_regressions(rep: dict) -> list:
    """DRC and ERC regressions of an edit report; applying the copy needs explicit approval of each."""
    return [x for part in ("drc", "erc") for x in rep.get(part, {}).get("regressions") or []]


def _approval_findings(rep: dict) -> Counter:
    """Everything in an edit report that applying the copy records as accepted."""
    gate = rep.get("acceptance") or {}
    return Counter([*edit_regressions(rep), *gate.get("route_findings", ()), *gate.get("board_findings", ())])


def excluded_findings(rep: dict) -> list:
    """The board findings about violations a DRC exclusion hides."""
    return [e["text"] for e in rep["acceptance"]["diagnostics"].get("excluded_changes", ())]


def edit_result(run: Run, label: str, command: str, rep: dict) -> dict:
    """Structured result of a command whose stdout is print_edit_summary: the report path and the gate's lists."""
    return {"command": command, "label": label, "edit_report": str(run.reports / f"edit-{label}.json"),
            "regressions": edit_regressions(rep),
            **{k: v for k, v in rep["acceptance"].items() if k != "diagnostics"},  # blockers and approval findings
            **{k: rep[k] for k in ("place", "fillet") if k in rep}}


def edit_apply(run: Run, label: str, reason: str, *, strict: bool = False, allow_open=()) -> dict:
    """Apply exactly the checked copy to work/: all files or none (undone on any failure)."""
    if allow_open and not strict:
        die("--allow-open requires --strict")
    cand = f"manual:{label}"
    _refuse_applied(run, label)
    if run.work_pcb_unjournaled():
        die("the work PCB changed outside kai since the last accept/rollback; investigate first")
    work, root, pf, rels = run.tree("work"), _edit_root(run, label), run.project_files("work"), run.meta["copied_dirs"]
    report = run.reports / f"edit-{label}.json"
    prior = read_json(report)
    if not (root / EDIT_MARKER).exists():
        die(f"no prepared edit copy at {root}")
    checked = (prior or {}).get("copy_sha256")
    if checked != tree_hashes(tree_files(root, rels)):
        die(f"the edit copy differs from its last check (or was never checked); run `kai edit {run.path.name} "
            f"{label} --check`, review {report} with the user, then apply")
    rep = edit_check(run, label, strict=strict, allow_open=allow_open)
    print_edit_summary(run, rep)
    if rep["copy_sha256"] != checked:
        die("the edit copy changed during the check; check again")
    if rep["work_changed_since_prepare"]:
        die(f"work/ changed since this copy was prepared {rep['work_changed_since_prepare']}; applying would "
            "revert those changes. " + _stale_hint(run, label))
    files = rep["files"]
    if files["missing_in_copy"]:
        die(f"work files are missing from the copy {files['missing_in_copy']}; apply never deletes work files. "
            "Restore them in the copy, then --check again")
    to_copy, added = files["changed"] + files["added"], files["added"]
    if not to_copy:
        die("the edit copy does not differ from work/; nothing to apply")
    if rep["acceptance"]["blocking"]:
        die("the acceptance gate refuses this edit (user approval does not override it): "
            + "; ".join(rep["acceptance"]["blocking"]) + f" (details: {report})")
    if unseen := list((_approval_findings(rep) - _approval_findings(prior)).elements()):
        die("this check has findings that the last one did not show, so nobody approved them: " + "; ".join(unseen)
            + f"; review {report} with the user, then apply again")
    regressions = edit_regressions(rep)
    reason += f" [accepted despite: {'; '.join(regressions)}]" if regressions else ""
    findings = rep["acceptance"]["route_findings"]
    reason += f" [accepted despite the routing policy: {'; '.join(findings)}]" if findings else ""
    excluded = excluded_findings(rep)
    findings = [f for f in rep["acceptance"]["board_findings"] if f not in excluded]
    reason += f" [accepted board restriction or pad copper losses: {'; '.join(findings)}]" if findings else ""
    reason += f" [accepted changed violations under DRC exclusions: {'; '.join(excluded)}]" if excluded else ""
    dru = pf["dir"] / f"{run.meta['project_name']}.kicad_dru"
    always = [p.relative_to(work).as_posix() for p in (pf["pcb"], pf["pro"], dru) if p.exists()]
    layout = snapshot_layout(run, sorted(set(files["changed"]) | set(always)))
    snap_dir = run.path / "snapshots" / f"{len(run.meta['accepted']) + 1:03d}-before-manual-{label}"
    if snap_dir.exists() or snapshot_sidecar(snap_dir).exists():
        die(f"snapshot already exists (left by an earlier failure?): {snap_dir}; inspect it before applying")
    # the check (DRC) can take minutes: verify nothing moved since, right before copying
    base = read_json(root / EDIT_MARKER)["base_sha256"]
    if run.work_pcb_unjournaled() or _work_changes_since_prepare(base, tree_hashes(tree_files(work, rels))):
        die("work/ changed during the check; " + _stale_hint(run, label))
    if tree_hashes(tree_files(root, rels)) != checked:
        die("the edit copy changed during the check; check again")
    entry = {"candidate": cand, "snapshot": str(snap_dir), "at": now(), "reason": reason}
    if strict:
        entry["strict"] = rep["strict"]
    new_dirs = set()
    for rel in added:
        d = (work / rel).parent
        while d != work and not d.exists():
            new_dirs.add(d.relative_to(work).as_posix())
            d = d.parent
    created_dirs = sorted(new_dirs, key=lambda r: (-r.count("/"), r))
    snap_of = {r: s for s, r in layout.items()}
    done = []  # work files replaced or created so far, in order
    snaps_parent_created = not snap_dir.parent.exists()
    try:
        snap_dir.mkdir(parents=True)
        for s, r in layout.items():
            copy_file(work / r, snap_dir / s)
        write_json(snapshot_sidecar(snap_dir), {"files": layout, "added": added, "created_dirs": created_dirs})
        croot = root.resolve()
        for rel in to_copy:
            src = root / rel
            if src.is_symlink() or not src.resolve().is_relative_to(croot):
                raise ValueError(f"source is a link or resolves outside the copy: {src}")
            _atomic_copy(src, work / rel)
            done.append(rel)
        run.meta["accepted"].append(entry)
        run.save()  # atomic (temp + os.replace): a failure leaves run.json as it was
    except BaseException as exc:
        if run.meta["accepted"] and run.meta["accepted"][-1] is entry:
            run.meta["accepted"].pop()
        errors = []
        for rel in reversed(done):  # undo only what this apply replaced or created
            try:
                if rel in snap_of:
                    _atomic_copy(snap_dir / snap_of[rel], work / rel)
                else:
                    (work / rel).unlink(missing_ok=True)
            except BaseException as undo_exc:
                errors.append(f"{rel}: {type(undo_exc).__name__}: {undo_exc}")
        _remove_empty_dirs(work, created_dirs)
        if errors:
            die(f"apply failed ({type(exc).__name__}: {exc}) and undoing it failed for {errors}; the snapshot "
                f"{snap_dir} and its sidecar {snapshot_sidecar(snap_dir).name} are kept: restore those files from "
                "it by hand (the sidecar maps snapshot -> work paths; files listed as added are to be deleted), "
                "then delete the snapshot folder and sidecar before retrying", 3)
        with contextlib.suppress(OSError, ValueError):
            remove_tree(snap_dir, run.path)
        snapshot_sidecar(snap_dir).unlink(missing_ok=True)
        if snaps_parent_created and snap_dir.parent.is_dir() and not any(snap_dir.parent.iterdir()):
            snap_dir.parent.rmdir()
        die(f"apply failed and was undone; work/ is unchanged ({type(exc).__name__}: {exc})", 3)
    run.record_work_pcb()
    run.journal("manual-edit", **entry)
    rep["applied"] = {**entry, "copied": to_copy, "added": added, "snapshotted": layout}
    write_json(report, rep)
    return entry


def cmd_edit(a) -> int:
    run = Run.resolve(a.run)
    strict, allow_open = getattr(a, "strict", False), getattr(a, "allow_open", ())
    if allow_open and not strict:
        die("--allow-open requires --strict")
    if a.prepare and (strict or allow_open):
        die("--strict and --allow-open only go with --check or --apply")
    if a.force and not a.prepare:
        die("--force only goes with --prepare")
    if a.prepare:
        copy = edit_prepare(run, a.label, a.force)
        print_json({"edit_copy": str(_edit_root(run, a.label)), "project_dir": str(copy["dir"]),
                    "pcb": str(copy["pcb"])})
    elif a.check:
        rep = edit_check(run, a.label, strict=strict, allow_open=allow_open)
        give_result(edit_result(run, a.label, "kai edit --check", rep))
        print_edit_summary(run, rep)
    else:
        if not a.reason:
            die("--apply needs --reason")
        print_json(edit_apply(run, a.label, a.reason, strict=strict, allow_open=allow_open))
    return 0


def load_placement_spec(path: Path) -> dict:
    """{ref: [x_mm, y_mm, rotation_deg, "F"|"B"]} (review/placement-spec.json format)."""
    if not path.is_file():
        die(f"placement spec not found: {path}")
    spec = read_json(path)
    if not isinstance(spec, dict) or not spec:
        die(f"placement spec must be a non-empty JSON object: {path}")
    bad = [ref for ref, v in spec.items()
           if not (isinstance(v, list) and len(v) == 4
                   and all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in v[:3])
                   and v[3] in ("F", "B"))]
    if bad:
        die(f"placement spec entries must be [x_mm, y_mm, rotation_deg, 'F'|'B']: {bad[:20]}")
    return spec


def _check_not_stale(run: Run, label: str, marker: dict, when: str) -> None:
    rels = run.meta["copied_dirs"]
    if stale := _work_changes_since_prepare(marker["base_sha256"], tree_hashes(tree_files(run.tree("work"), rels))):
        die(f"work/ changed {when} {stale}; " + _stale_hint(run, label))


def prepared_edit_copy(run: Run, label: str, *, what: str) -> tuple[Path, dict, Path, dict]:
    """Validate an existing, unapplied, non-stale edit copy; return (root, marker, copy_pcb, hashes)."""
    from . import pcb_io
    from .pcb_contract import ContractError
    root = _edit_root(run, label)
    _refuse_applied(run, label)
    marker = read_json(root / EDIT_MARKER)
    if not marker:
        die(f"no prepared edit copy at {root} (use `kai edit <run> {label} --prepare`)")
    _check_not_stale(run, label, marker, "since this copy was prepared")
    try:
        copy_pcb = pcb_io.resolve_board(run, f"edit:{label}")
        hashes = pcb_io.input_hashes(run, copy_pcb)
    except ContractError as exc:
        die(f"{what} refused: {exc}")
    return root, marker, copy_pcb, hashes


def publish_edit_board(
    run: Run, label: str, copy_pcb: Path, hashes: dict, marker: dict, tmp_out: Path, *,
    what: str, temp: Path | None = None, extras: tuple[tuple[Path, Path], ...] = (),
    report_meta: tuple[str, dict] | None = None,
) -> dict:
    """Validate temp output, recheck hashes/STALE, atomically replace copy PCB, run edit_check, or roll back."""
    from . import pcb_build, pcb_io
    from .pcb_contract import ContractError
    if not tmp_out.is_file() or entry_problem(tmp_out):
        die(f"{what} produced no valid output PCB" + (f" (see {temp})" if temp else ""))
    report, nested = run.reports / f"edit-{label}.json", run.reports / f"edit-{label}"
    try:
        pcb_io.check_input_hashes(run, copy_pcb, hashes)
        prior_nested = pcb_build._files(nested)
    except ContractError as exc:
        die(f"{what} refused before publish: {exc}")
    _check_not_stale(run, label, marker, f"during {what}")
    prior_board = copy_pcb.read_bytes()
    extra_pairs = [(src, dst) for src, dst in extras if src.is_file()]
    priors = [(dst, dst.read_bytes() if dst.is_file() else None)
              for _, dst in extras] + [(report, report.read_bytes() if report.is_file() else None)]
    out_sha, replaced = sha256_file(tmp_out), False
    try:
        _atomic_copy(tmp_out, copy_pcb)
        replaced = True
        if sha256_file(copy_pcb) != out_sha:
            raise RuntimeError(f"edit copy differs from {what} output after replacement")
        for src, dst in extra_pairs:
            _atomic_copy(src, dst)
        rep = edit_check(run, label)
        if report_meta is not None:
            key, value = report_meta
            rep[key] = value
            write_json(report, rep)
    except BaseException as exc:
        try:
            if replaced:
                if sha256_file(copy_pcb) != out_sha:
                    raise RuntimeError("edit copy changed after replacement; left as is")
                write_bytes(copy_pcb, prior_board)
            for path, data in priors:
                path.unlink(missing_ok=True) if data is None else write_bytes(path, data)
            pcb_build._put_back(nested, prior_nested, run.path)
        except BaseException as undo:
            kept = f"; files kept in {temp}" if temp is not None else ""
            die(f"{what} check failed ({type(exc).__name__}: {exc}) and rollback failed "
                f"({type(undo).__name__}: {undo}){kept}", 3)
        raise
    return rep


def _place_continue(run: Run, label: str, spec_path: Path, spec: dict) -> dict:
    from . import pcb_io
    from .kicad_backend import get_backend
    from .pcb_contract import ContractError
    root, marker, copy_pcb, hashes = prepared_edit_copy(run, label, what="place --continue")
    try:
        temp = pcb_io.allocate_temp(run, "place")
        dest_spec, dest_log = pcb_io._safe(run, root / "placement-spec.json"), pcb_io._safe(run, root / "place.log")
    except ContractError as exc:
        die(f"place --continue refused: {exc}")
    tmp_spec, tmp_log, tmp_out = temp / "placement-spec.json", temp / "place.log", fresh_output(temp / copy_pcb.name, run.path)
    write_json(tmp_spec, spec)
    res = get_backend().place(copy_pcb, tmp_spec, tmp_out, timeout=600, log=tmp_log, runner=run_cmd)
    if res.returncode != 0:
        die(f"placement failed: {(res.stderr or res.stdout).strip()[-800:]} (log: {tmp_log})")
    result = res.payload
    if not (isinstance(result, dict) and type(result.get("placed")) is int
            and isinstance(result.get("flipped"), list) and isinstance(result.get("locked_moved"), list)):
        die(f"placement printed no valid result (see {tmp_log}): {res.stdout.strip()[-300:]}")
    rep = publish_edit_board(
        run, label, copy_pcb, hashes, marker, tmp_out, what="place --continue", temp=temp,
        extras=((tmp_spec, dest_spec), (tmp_log, dest_log)),
        report_meta=("place", {"spec": str(spec_path), **result}),
    )
    with contextlib.suppress(OSError, ValueError):
        remove_tree(temp, run.path)
    return rep


def cmd_place(a) -> int:
    run = Run.resolve(a.run)
    continue_edit = bool(getattr(a, "continue_edit", False))
    if continue_edit and a.force:
        die("--continue cannot be combined with --force")
    if hazard := path_hazard(a.spec):
        die(f"placement spec {a.spec} is a {hazard}: not touched")
    spec_path = Path(a.spec)
    if not spec_path.exists() and not spec_path.is_absolute():
        spec_path = run.path / spec_path  # run-relative, e.g. review/placement-spec.json
    spec_path = spec_path.resolve()
    spec = load_placement_spec(spec_path)
    if not run.project_files("work")["pcb"].exists():
        die("the work project has no PCB")
    if continue_edit:
        rep = _place_continue(run, a.label, spec_path, spec)
        give_result(edit_result(run, a.label, "kai place", rep))
        print_edit_summary(run, rep)
        print(apply_hint(run, a.label, rep))
        return 0
    copy = edit_prepare(run, a.label, a.force)
    root = _edit_root(run, a.label)
    write_json(root / "placement-spec.json", spec)
    from .kicad_backend import get_backend
    res = get_backend().place(copy["pcb"], root / "placement-spec.json",
                              fresh_output(copy["pcb"], run.path, keep=True),
                              timeout=600, log=root / "place.log", runner=run_cmd)
    rc, out, err = res.returncode, res.stdout, res.stderr
    if rc != 0:
        remove_tree(root, run.path)  # created above by this command; nothing else lives there
        die(f"placement failed: {(err or out).strip()[-800:]}")
    result = res.payload
    if result is None:
        die(f"placement printed no result (see {root / 'place.log'}): {out.strip()[-300:]}")
    rep = edit_check(run, a.label)
    rep["place"] = {"spec": str(spec_path), **result}
    write_json(run.reports / f"edit-{a.label}.json", rep)
    give_result(edit_result(run, a.label, "kai place", rep))
    print_edit_summary(run, rep)
    print(apply_hint(run, a.label, rep))
    return 0
