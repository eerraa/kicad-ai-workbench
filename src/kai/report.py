"""Bench-prep, gate, final checks, report, status and doctor commands."""
from __future__ import annotations

import contextlib
import datetime as dt
import fnmatch
import importlib.metadata
import json
import os
import re
import shutil
import sys
from collections import defaultdict
from pathlib import Path

from .core import (
    EXE, FREEROUTING_JAR, HAPPY_SCRIPTS, JAVA, KICAD_BIN, KICAD_CLI, KICAD_PY, KICAD_SETTINGS_VERSION, OPS, SETTINGS,
    VENV_PY, VENV_SCRIPTS, WORKBENCH, copy_file, data_root_info, die, ensure_kicad_config, fresh_output, inside, last_json,
    brief, give_result, is_link, now, path_hazard, print_json, read_json, run_cmd, write_json, write_text,
)
from .run import Run, _walk
from .lifecycle import list_runs
from .profiles import run_profile, settings_style, style_info
from .project import tool_versions, verify_source
from .schematic import run_erc, run_netlist
from .board import (UNCLASSIFIED, board_facts, compute_metrics, critical_classified, critical_set, integrity,
                    run_drc)
from .board_findings import board_changes, cut_lands, land_text
from .routing import _load_candidates
from .rules import RuleBaselineError, ignoring_rules, load_rules_baseline, rule_relaxations
from .acceptance import project_rule_changes, rule_effect
from .export import GATE_EVIDENCE_FILES, LEGACY_UNBOUND, gate_binding, gate_integrity, work_files


# --------------------------------------------------------------------------
# gate, final verification, report, status, doctor
# --------------------------------------------------------------------------

def cmd_bench_prep(a) -> int:
    """Remove tracks and vias from a benchmark run's work PCB."""
    run = Run.resolve(a.run)
    if not a.i_understand_this_is_a_benchmark:
        die("bench-prep deletes all tracks; pass --i-understand-this-is-a-benchmark")
    pf = run.project_files("work")
    from .kicad_backend import get_backend
    tmp = fresh_output(run.path / "scratch" / "stripped.kicad_pcb", run.path)
    res = get_backend().strip(pf["pcb"], tmp, timeout=600, runner=run_cmd)
    if res.returncode != 0:
        die(f"strip failed: {res.stderr.strip()[-300:]}")
    copy_file(tmp, pf["pcb"])
    result = res.payload or {}
    run.meta["benchmark"] = {"stripped": result, "at": now()}
    run.save()
    run.record_work_pcb()
    run.journal("bench-prep", **run.meta["benchmark"])
    print_json(run.meta["benchmark"])
    return 0


def _validate_gate_pass_evidence(run: Run, bound: dict, reason: str) -> None:
    """Enforce required review evidence files and finding_id justification for confirmed error findings."""
    missing_ev = [rel for rel in GATE_EVIDENCE_FILES if not bound["evidence"].get(rel)]
    if missing_ev:
        die(f"cannot record schematic gate PASS while required review evidence file(s) are missing: "
            f"{', '.join(missing_ev)} (run `kai erc`, `kai happy`, and `kai review-merge` first)")
    try:
        summary = json.loads((run.path / "reports" / "deep-review-summary.json").read_text(encoding="utf-8"))
        deep_review = json.loads((run.path / "analysis" / "deep_review.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        die(f"cannot record schematic gate PASS with unreadable review evidence: {exc}")
    if not isinstance(summary, dict) or not isinstance(deep_review, dict):
        die("cannot record schematic gate PASS: review evidence files must be JSON objects")
    if summary.get("error"):
        die(f"cannot record schematic gate PASS while deep-review summary records an error: {summary['error']}")
    from .review_plan import require_complete
    require_complete(run, summary)
    bound_inputs = summary.get("bound_inputs")
    if summary.get("source") != "kai review-merge" or not isinstance(bound_inputs, dict):
        die("cannot record schematic gate PASS: reports/deep-review-summary.json is missing `kai review-merge` "
            "provenance (`bound_inputs`); do not hand-write review summaries — run `kai erc`, `kai happy`, and "
            "`kai review-merge` first")
    stale: list[str] = []
    if bound_inputs.get("schematic_sheets") != bound["schematic_sheets"]:
        stale.append("schematic sheets changed after review-merge")
    if bound_inputs.get("erc_settings_sha256") != bound["erc_settings_sha256"]:
        stale.append("project ERC settings changed after review-merge")
    if bound_inputs.get("erc_work_sha256") != bound["evidence"].get("reports/erc-work.json"):
        stale.append("reports/erc-work.json changed or was missing during review-merge")
    if bound_inputs.get("deep_review_sha256") != bound["evidence"].get("analysis/deep_review.json"):
        stale.append("analysis/deep_review.json changed after review-merge")
    if stale:
        die("cannot record schematic gate PASS with stale review evidence (" + "; ".join(stale) +
            "); re-run `kai erc`, `kai happy`, and `kai review-merge`")
    error_ids: list[str] = []
    unverified_local_pdfs: list[str] = []
    ds_dir = run.project_files("work")["dir"] / "datasheets"
    local_pdf_stems = {
        p.stem.casefold() for p in ds_dir.glob("*.pdf") if p.is_file()
    } if ds_dir.is_dir() else set()
    findings = deep_review.get("findings")
    if isinstance(findings, list):
        for item in findings:
            if not isinstance(item, dict):
                continue
            if item.get("severity") == "error":
                fid = item.get("finding_id")
                if isinstance(fid, str) and fid.strip():
                    error_ids.append(fid.strip())
            if item.get("evidence_checked") == "partial" and local_pdf_stems:
                ev = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
                cites = ev.get("datasheet") if isinstance(ev.get("datasheet"), list) else []
                for cite in cites:
                    if isinstance(cite, dict):
                        mpn = str(cite.get("mpn") or "").strip()
                        stem = mpn[:-4] if mpn.lower().endswith(".pdf") else mpn
                        sanitized = re.sub(r"[^A-Za-z0-9_.-]", "_", stem)
                        matched = (
                            sanitized if sanitized and sanitized.casefold() in local_pdf_stems
                            else stem if stem and stem.casefold() in local_pdf_stems
                            else ""
                        )
                        if matched:
                            fid = item.get("finding_id") or item.get("summary") or matched
                            unverified_local_pdfs.append(f"{fid} ({matched}.pdf)")
    if unverified_local_pdfs:
        die(f"cannot record schematic gate PASS while datasheet citation(s) for existing local PDF(s) "
            f"remained `partial` (pdftotext verification did not run): {', '.join(dict.fromkeys(unverified_local_pdfs))}; "
            f"check `kai doctor` / `kai pdftotext` and re-run `kai review-merge`")
    uncited = [fid for fid in dict.fromkeys(error_ids) if fid not in reason]
    if uncited:
        die(f"cannot record schematic gate PASS while confirmed deep-review error finding(s) are not addressed "
            f"in --reason by finding_id: {', '.join(uncited)}")


def cmd_gate(a) -> int:
    run = Run.resolve(a.run)
    record = {"status": a.status, "reason": a.reason, "at": now()}
    if a.status == "PASS":
        bound = gate_binding(run)
        if bound["outside_work"]:
            die(f"cannot record schematic gate PASS while sheets resolve outside work/: "
                f"{', '.join(bound['outside_work'])}")
        if bound["missing_sheets"] or not bound["schematic_sheets"]:
            missing = bound["missing_sheets"] or ["(no schematic sheet found)"]
            die(f"cannot record schematic gate PASS while referenced schematic sheet(s) are missing: "
                f"{', '.join(missing)}")
        _validate_gate_pass_evidence(run, bound, a.reason)
        record["bound"] = bound
    run.meta["gate"] = record
    run.save()
    run.journal("gate", status=a.status, reason=a.reason,
                **({"bound_sheets": len(record["bound"]["schematic_sheets"])} if "bound" in record else {}))
    print_json(run.meta["gate"])
    return 0


def _netlist_diff(run: Run) -> dict:
    from .schematic import lookup_lcsc, lookup_manufacturer, lookup_mpn
    o = read_json(run.reports / "netlist-original.parsed.json")
    w = read_json(run.reports / "netlist-work.parsed.json")

    def pinmap(nl):
        """Pin -> its net, or the sorted nets of a pin number that several pins of the symbol share."""
        nets = defaultdict(set)
        for n in nl["nets"]:
            for nd in n["nodes"]:
                nets[f'{nd["ref"]}.{nd["pin"]}'].add(n["name"])
        return {pin: sorted(names) if len(names) > 1 else next(iter(names)) for pin, names in nets.items()}

    def mpn_of(c):
        return c.get("mpn") or lookup_mpn(c.get("fields"), c.get("properties"))

    def comps(nl):
        return {c["ref"]: (c["value"], c["footprint"], mpn_of(c), c["dnp"]) for c in nl["components"]}

    def procurement(nl):
        return {
            c["ref"]: {
                "mpn": mpn_of(c),
                "lcsc": c.get("lcsc") or lookup_lcsc(c.get("fields"), c.get("properties")),
                "manufacturer": c.get("manufacturer") or lookup_manufacturer(c.get("fields"), c.get("properties")),
            }
            for c in nl["components"]
        }

    po, pw, co, cw, pro, prw = pinmap(o), pinmap(w), comps(o), comps(w), procurement(o), procurement(w)
    return {
        "pins_changed": {k: [po.get(k), pw.get(k)] for k in sorted(set(po) | set(pw)) if po.get(k) != pw.get(k)},
        "components_changed": {k: [co.get(k), cw.get(k)] for k in sorted(set(co) | set(cw)) if co.get(k) != cw.get(k)},
        "procurement_changed": {
            k: [pro.get(k), prw.get(k)] for k in sorted(set(pro) | set(prw)) if pro.get(k) != prw.get(k)
        },
    }


def cmd_final(a) -> int:
    from .check_inputs import external_libraries
    from .source_apply import work_snapshot, work_stable
    run = Run.resolve(a.run)
    apply_work = work_snapshot(run)
    pf, po = run.project_files("work"), run.project_files("original")
    wf_now = work_files(run)
    gi_before = gate_integrity(run, current_work=wf_now)
    if gi_before["invalidated"] and isinstance(run.meta.get("gate"), dict):
        run.meta["gate"]["invalidated"] = {"at": now(), "reasons": gi_before["reasons"]}
        run.save()
    # 2: `pins_changed` lists the nets of a pin number that several pins share, and the pad changes in
    # `pcb_integrity_vs_original` are those of kai.edit-report/2. Older reports state no schema.
    res = {"schema": "kai.final/2", "at": now(), "gate": run.meta.get("gate"), "gate_integrity": gi_before,
           "work_pcb_changed_outside_kai": run.work_pcb_unjournaled(),
           # the files these checks describe: kai export compares against them before calling an export VERIFIED
           "work_files": wf_now}
    res["erc_work"] = {k: v for k, v in run_erc(run, "work", True).items() if k != "violations"}
    gi_after = gate_integrity(run, current_work=wf_now)
    if gi_after["invalidated"] and not gi_before["invalidated"] and isinstance(run.meta.get("gate"), dict):
        run.meta["gate"]["invalidated"] = {"at": now(), "reasons": gi_after["reasons"]}
        run.save()
    gi = gi_after if gi_after["invalidated"] else gi_before
    res["gate"] = run.meta.get("gate")
    res["gate_integrity"] = gi
    res["erc_original"] = {k: v for k, v in run_erc(run, "original").items() if k != "violations"}
    res["erc_settings_unchanged"] = res["erc_work"]["settings"]["sha256"] == res["erc_original"]["settings"]["sha256"]
    try:
        baseline = load_rules_baseline(run)
    except RuleBaselineError as exc:
        baseline = None
        res["rules_baseline_error"] = str(exc)
    if baseline is not None:
        from .schematic import erc_settings_fingerprint
        res["erc_settings_unchanged_vs_baseline"] = (
            res["erc_work"]["settings"]["sha256"] == erc_settings_fingerprint(baseline["pro"])["sha256"]
        )
        res["rules_baseline"] = {
            "seq": baseline["seq"], "refreshes": len(baseline["records"]),
            "accepted_count": baseline["accepted_count"], "files": baseline["files"],
            "cumulative_vs_original": rule_relaxations(po["pro"], po["pro"].with_suffix(".kicad_dru"),
                                                       baseline["pro"], baseline["dru"]),
        }
    run_netlist(run, "work", True)
    run_netlist(run, "original")
    res["schematic_changes"] = _netlist_diff(run)
    res["work_pcb_missing"] = po["pcb"].exists() and not pf["pcb"].exists()
    if pf["pcb"].exists():
        wf = board_facts(pf["pcb"], fresh_output(run.reports / "facts-work.json", run.path))
        drc = run_drc(pf["pcb"], run.reports, "final")
        res["drc_final"] = {k: drc[k] for k in ("by_severity", "by_type", "excluded_by_type", "unconnected_count",
                                                "parity_count", "ignored_checks")}
        res["drc_final"]["ignoring_custom_rules"] = ignoring_rules(pf["pro"].with_suffix(".kicad_dru"))
        res["drc_final"]["parity"] = drc["parity"][:30]
        if po["pcb"].exists():
            of = board_facts(po["pcb"], fresh_output(run.reports / "facts-original.json", run.path))
            res["pcb_integrity_vs_original"] = integrity(of, wf, critical_set(run))
            res["board_changes_vs_original"] = board_changes(of, wf)
        else:  # board created in this run: nothing to compare against
            res["pcb_integrity_vs_original"] = {"ok": None, "note": "original project has no PCB"}
        res["cut_lands"], res["has_board_outline"] = cut_lands(wf)["numbered"], wf.get("has_board_outline")
        m = compute_metrics(wf, pf["pro"])
        res["metrics_final"] = m["totals"]
        res["netclass_width_violations"] = m["netclass_width_violations"]
        res["width_semantics"] = m.get("width_semantics")
        res["preferred_width_deviations"] = m.get("preferred_width_deviations", [])
        res["critical_nets"] = {n: {"length": m["per_net"].get(n, {}).get("length", 0.0),
                                    "vias": m["per_net"].get(n, {}).get("vias", 0)}
                                for n in sorted(critical_set(run))} if critical_classified(run) else None
        # AGENTS.md rule 3 by effect: violations on the work board hidden by work's rule files (vs the active
        # rule baseline: latest verified rules-baseline, else original/) or board clearance settings (vs original/)
        res["rule_effect_vs_original"] = rule_effect(run, run.tree("work"), pf["pcb"], run.reports / "final-rules",
                                                     "final")
    res["rule_changes_vs_original"] = project_rule_changes(run, run.tree("work"))
    src = verify_source(run)
    res["source_unchanged"] = src["source_unchanged"]
    res.update({k: src[k] for k in ("source_acceptable", "approved_source_applies",
                                   "unapproved_source_changes", "source_apply_record_errors",
                                   "approved_rules_refreshes", "rules_baseline_seq") if k in src})
    res["source_apply_work_files"] = work_snapshot(run)
    res["source_apply_work_stable"] = work_stable(apply_work, res["source_apply_work_files"])
    res["external_libraries"] = external_libraries(run)  # kai export notes a later change of these
    res["source_added"] = src.get("added")  # informational; None when the run has no init-time listing
    res["verdict"] = final_verdict(res)
    write_json(run.reports / "final.json", res)
    run.journal("final", gate=gi["status"], verdict=res["verdict"]["status"])
    print_json({k: v if k == "verdict" else brief(v) for k, v in res.items()} |
               {"schematic_changes": {k: len(v) for k, v in res["schematic_changes"].items()},
                "report": str(run.reports / "final.json")})
    return 0 if res["verdict"]["status"] == "PASS" else 1


def final_verdict(res: dict) -> dict:
    """PASS only when every final check is clean; the schematic gate is reported separately.

    PCB integrity vs the original is a note, not a reason: approved kai changes (rip-up via accept,
    placement via edit --apply) differ from the original by design and are checked against their own
    baseline when applied; edits outside kai fail via work_pcb_changed_outside_kai.
    """
    reasons, notes = [], []
    if not res.get("source_acceptable", res.get("source_unchanged")):
        reasons.append("source project changed or missing files since init (reports/source-check.json)")
    if res.get("source_apply_work_stable") is False:
        reasons.append("work files changed during final")
    gi = res.get("gate_integrity") or {}
    if gi.get("invalidated"):
        reasons.append(f"schematic gate PASS invalidated: {'; '.join(gi.get('reasons') or [])}")
    elif gi.get("status") == LEGACY_UNBOUND:
        notes.append("schematic gate PASS is LEGACY_UNBOUND (no hash binding): exports remain UNVERIFIED EXPERIMENT "
                     "until re-verified and re-gated")
    if res.get("approved_source_applies"):
        notes.append(f"{len(res['approved_source_applies'])} recorded approved source apply file(s)")
    if n := res["erc_work"]["by_severity"].get("error", 0):
        reasons.append(f"work ERC errors: {n}")
    if res.get("work_pcb_missing"):
        reasons.append("work PCB missing (the original has one): DRC, connectivity and integrity not checked")
    if res.get("work_pcb_changed_outside_kai"):
        reasons.append("work PCB changed outside kai")
    if d := res.get("drc_final"):
        if n := d["by_severity"].get("error", 0):
            reasons.append(f"DRC errors: {n}")
        if n := d.get("unconnected_count"):
            reasons.append(f"unconnected items: {n}")
        if n := d.get("parity_count"):
            reasons.append(f"schematic parity issues: {n}")
        if res.get("width_semantics") != "preferred-width/1" and res.get("netclass_width_violations"):
            reasons.append("legacy netclass width evaluation requires reevaluation; not proof of a hard-rule violation")
        if n := len(res.get("preferred_width_deviations") or []):
            notes.append(f"preferred-width deviations: {n}; review physical requirements separately")
    if "critical_nets" in res and res["critical_nets"] is None:
        notes.append(UNCLASSIFIED)
    integ = res.get("pcb_integrity_vs_original") or {}
    if integ.get("ok") is False:
        counts: dict = {}
        for issue in integ.get("issues", []):
            c = counts.setdefault(issue.get("type"), [0, 0])
            c[0] += 1
            c[1] += len(issue["nets"]) if isinstance(issue.get("nets"), dict) else 0
        summary = ", ".join(f"{t} {n}" + (f" ({nets} nets)" if nets else "")
                            for t, (n, nets) in sorted(counts.items(), key=lambda kv: str(kv[0])))
        notes.append(f"PCB differs from the original: {summary}. Expected for journaled kai changes (accept/"
                     "optimize rip-up, edit --apply placement), each checked against its own baseline when "
                     "applied; see pcb_integrity_vs_original")
    rc = res.get("rule_changes_vs_original") or {}
    errors = rc.get("errors", [])
    reasons += errors  # "cannot read rule file ...": the comparison is incomplete
    if (rb_err := res.get("rules_baseline_error")) and rb_err not in reasons:
        reasons.append(rb_err)
    rb = res.get("rules_baseline")
    rb_tag = f"{rb['seq']:03d}" if isinstance(rb, dict) and rb.get("seq") else None
    rule_ref = f"rules baseline {rb_tag}" if rb_tag else "original"
    effect_ref = (f"rules baseline {rb_tag} and the original's clearance settings" if rb_tag
                  else "the original's rule files and clearance settings")
    reasons += [f"rule relaxed vs {rule_ref}: {x}" for x in rc.get("relaxed", []) if x not in errors]
    reasons += [f"{x} on the work board (vs {effect_ref})"
                for x in (res.get("rule_effect_vs_original") or {}).get("relaxed", [])]
    notes += [f"rule changed vs {rule_ref} (for review, not a relaxation): {x}" for x in rc.get("changed", [])]
    if rb_tag:
        cum = rb.get("cumulative_vs_original") or {}
        cum_rel, cum_chg = cum.get("relaxed") or [], cum.get("changed") or []
        notes.append(f"rules baseline refreshed {rb['seq']} time(s) from source (cumulative vs original: "
                     f"{len(cum_rel)} relaxation(s), {len(cum_chg)} other change(s))")
        notes += [f"rules baseline relaxed vs original (user source refresh): {x}" for x in cum_rel]
        notes += [f"rules baseline changed vs original (user source refresh): {x}" for x in cum_chg]
    return {"status": "FAIL" if reasons else "PASS", "reasons": reasons, "notes": notes}


def cmd_report(a) -> int:
    from .evidence import report_lines as evidence_lines
    run = Run.resolve(a.run)
    R = run.reports
    final = read_json(R / "final.json", {})
    comp = read_json(R / "comparison.json", [])
    happy = read_json(R / "happy-summary.json", {})
    gate = run.meta.get("gate", {})
    gi = gate_integrity(run)
    try:
        current_tools = tool_versions()
    except OSError as exc:
        current_tools = {"probe_status": "unavailable", "error": f"{type(exc).__name__}: {exc}"}
    generated_at = now()
    gate_line = f"**Schematic gate: {gi['status']}** — {gate.get('reason', '')}"
    if gi["invalidated"]:
        gate_line += f" (invalidated: {'; '.join(gi['reasons'])})"
    lines = [f"# kai run report — {run.meta['name']}", "",
             f"- Run: `{run.path}`", f"- Source (read-only): `{run.meta['source_project']}`",
             f"- Created: {run.meta['created']}",
             f"- Tools at run creation ({run.meta['created']}): "
             f"`{json.dumps(run.meta.get('tools', {}), ensure_ascii=False)}`",
             f"- Tools at report generation ({generated_at}): `{json.dumps(current_tools, ensure_ascii=False)}`",
             "", *evidence_lines(run), "## Gate", "", gate_line, ""]
    if gi["status"] != "PASS":
        lines += ["> Routing results in this run are **unverified experiments**, not production artwork.", ""]
    if final:
        v = final.get("verdict")
        lines += ["## Final verdict", "",
                  f"> Saved verification from {final.get('at', 'unknown time')}; historical evidence, "
                  "not verified against the current work files. The following final checks describe "
                  "that saved state, not a new validation.", "",
                  f"**Final verdict: {v['status']}** (schematic gate is separate: {gi['status']}"
                  + (f"; recorded {gi['recorded_status']}, invalidated" if gi["invalidated"] else "")
                  + ")"
                  if v else "**Final verdict: not recorded** — rerun `kai final`", ""]
        lines += [f"- {r}" for r in (v or {}).get("reasons", [])]
        notes = (v or {}).get("notes", [])
        if notes:
            lines += ["", f"Notes (informational, never FAIL): {len(notes)}"]
            lines += [f"- {n}" for n in notes[:60]]
            if len(notes) > 60:
                lines.append(f"- … {len(notes) - 60} more in reports/final.json (verdict.notes)")
        added = final.get("source_added")
        if added:
            lines += [f"- Source paths added since init (informational): {len(added)}"]
            lines += [f"  - `{p}`" for p in added[:40]]
        lines.append("")
        e = final.get("erc_work", {})
        lines += ["## Final ERC (work copy)", "", f"- By severity: `{e.get('by_severity')}`",
                  f"- Excluded: `{e.get('excluded_by_type')}`", f"- Ignored checks: `{e.get('ignored_checks')}`",
                  f"- ERC settings unchanged vs original: {final.get('erc_settings_unchanged')}"]
        if "erc_settings_unchanged_vs_baseline" in final:
            lines.append(f"- ERC settings unchanged vs rules baseline: {final['erc_settings_unchanged_vs_baseline']}")
        lines.append("")
        if rb := final.get("rules_baseline"):
            cum = rb.get("cumulative_vs_original") or {}
            lines += ["## Rules baseline refreshes", "",
                      f"- Active rules baseline: `rules-baseline/{rb['seq']:03d}` ({rb.get('refreshes', rb['seq'])} refresh(es))"]
            for x in (cum.get("relaxed") or [])[:40]:
                lines.append(f"- Cumulative relaxation vs original (user source refresh): {x}")
            for x in (cum.get("changed") or [])[:40]:
                lines.append(f"- Cumulative rule change vs original (user source refresh): {x}")
            lines.append("")
        elif rb_err := final.get("rules_baseline_error"):
            lines += ["## Rules baseline refreshes", "", f"- FAILED: {rb_err}", ""]
        sc = final.get("schematic_changes", {})
        proc_changed = sc.get("procurement_changed") or {}
        lines += ["## Schematic changes vs original", "",
                  f"- Pin/net changes: {len(sc.get('pins_changed', {}))}",
                  f"- Component changes: {len(sc.get('components_changed', {}))}",
                  f"- Procurement changes (MPN/LCSC/Manufacturer): {len(proc_changed)}", ""]
        for k, v in list(sc.get("pins_changed", {}).items())[:40]:
            lines.append(f"  - `{k}`: `{v[0]}` → `{v[1]}`")
        for k, v in list(sc.get("components_changed", {}).items())[:40]:
            lines.append(f"  - `{k}`: `{v[0]}` → `{v[1]}`")
        for k, v in list(proc_changed.items())[:40]:
            lines.append(f"  - `{k}` (procurement): `{v[0]}` → `{v[1]}`")
        if "drc_final" in final:
            d = final["drc_final"]
            lines += ["", "## Final DRC (work PCB, zones refilled, schematic parity on)", "",
                      f"- By severity: `{d.get('by_severity')}`",
                      f"- Excluded: `{d.get('excluded_by_type', 'not recorded')}`",
                      f"- Ignored checks: `{d.get('ignored_checks')}`",
                      f"- Custom rules with severity ignore (silent in strict DRC too): "
                      f"`{d.get('ignoring_custom_rules', 'not recorded')}`", f"- Unconnected items: {d.get('unconnected_count')}",
                      f"- Schematic parity issues: {d.get('parity_count')}",
                      f"- PCB integrity vs original (parts/placement/pad nets/zones/critical copper): "
                      f"{final['pcb_integrity_vs_original']['ok']}",
                      f"- Preferred-width deviations: {len(final.get('preferred_width_deviations', []))}"
                      if final.get("width_semantics") == "preferred-width/1" else
                      f"- Legacy netclass width findings (reevaluate): {len(final.get('netclass_width_violations', []))}",
                      f"- Metrics: `{json.dumps(final.get('metrics_final'))}`"]
            changes = final.get("board_changes_vs_original") or {}
            lines += [f"- Less restricted than the original: {e['text']}"
                      for e in (changes.get("rule_areas") or {}).get("relaxed", [])]
            if changes.get("outline_changed"):
                lines.append("- Board outline differs from the original")
            cut = final.get("cut_lands", [])
            lines += [f"- Lands cut by the board edge or a non-plated hole: {len(cut)}"
                      + (" (cuts by the edge not measured: no valid board outline)"
                         if final.get("has_board_outline") is False else "")]
            lines += [f"  - {land_text(land)}" for land in cut[:40]] + [""]
        lines += [f"- Source project unchanged since copy: {final.get('source_unchanged')}", ""]
    if comp:
        lines += ["## Routing comparison", "",
                  "> Saved historical comparison from `reports/comparison.json`; not verified against the "
                  "current work files. The work baseline is the state at comparison time, not necessarily "
                  "the latest accepted state. No new KiCad checks were run for this report.", "",
                  "| id | ok | unconnected | DRC err | DRC warn | parity | length mm | vias |"
                  " mean detour | width viol. | integrity | s |", "|" + "---|" * 12]
        for r in comp:
            label = "work(historical baseline)" if r["id"] == "work(current)" else r["id"]
            lines.append(f"| {label} | {r['ok']} | {r['unconnected']} | {r['drc_errors']} | {r['drc_warnings']} | "
                         f"{r['parity']} | {r['length_mm']} | {r['vias']} | {r['mean_detour']} | "
                         f"{r['width_violations']} | {r['integrity']} | {r['seconds']} |")
        lines.append("")
    if run.meta.get("accepted") or run.meta.get("rejected") or run.meta.get("rollbacks"):
        lines += ["## Accepted / rolled back", ""]
        for e in run.meta.get("accepted", []):
            lines.append(f"- ACCEPTED `{e['candidate']}` — {e['reason']}")
        for e in run.meta.get("rejected", []):
            lines.append(f"- ROLLED BACK `{e['candidate']}` — {'; '.join(e['reasons'])}")
        for e in run.meta.get("rollbacks", []):
            lines.append(f"- ROLLBACK to `{e['to']}` — {e.get('reason')}")
        lines.append("")
    dr = read_json(R / "deep-review-summary.json", {})
    if dr:
        lines += ["## Datasheet-grounded deep review (kicad-happy evidence gate)", "",
                  f"- Groups: `{json.dumps(dr.get('groups'))}`",
                  f"- Gate: {dr.get('gate_output')}"]
        if dr.get("error"):
            lines += [f"- FAILED: {dr['error']}", ""]
        else:
            lines += [f"- Verified by severity: `{json.dumps(dr.get('verified_by_severity'))}`; "
                      f"partial evidence: {dr.get('partial_evidence')}; "
                      f"quarantined (unverifiable claims): {len(dr.get('quarantined', []))}", ""]
            for e in dr.get("errors", []):
                lines.append(f"- ERROR {e}")
            lines.append("")
    if comp:
        lines += ["## Candidate details", ""]
        for c in _load_candidates(run, []):
            rt = c.get("route", {})
            excl = rt.get("excluded") or {}
            lines.append(f"- `{c['id']}` ({c['engine']}): ok={rt.get('ok')}, router {rt.get('seconds')} s, "
                         f"nets removed from router view={excl.get('removed_from_network', '-')}, "
                         f"stray copper stripped={rt.get('stray_copper_removed', '-')}"
                         + (f", error: {rt.get('error')}" if rt.get("error") else ""))
        lines.append("")
    if happy:
        lines += ["## kicad-happy analyzer steps", "", f"`{json.dumps(happy.get('steps'))}`", ""]
    notes = run.path / "review-notes.md"
    if notes.exists():
        lines += ["## Reviewer notes", "", notes.read_text(encoding="utf-8"), ""]
    out = R / "REPORT.md"
    write_text(out, "\n".join(lines))
    give_result({"report": str(out)})
    print(str(out))
    return 0


def cmd_status(a) -> int:
    run = Run.resolve(a.run)
    cands = [d.name for d in (run.path / "candidates").iterdir()] if (run.path / "candidates").exists() else []
    prof = run_profile(run)
    gi = gate_integrity(run)
    print_json({"run": str(run.path), "profile": prof.get("_chain"), "design_policy": prof.get("design_policy"),
                "style": style_info(prof), "gate": run.meta.get("gate"), "gate_integrity": gi,
                "accepted": run.meta.get("accepted"), "rejected": run.meta.get("rejected"),
                "candidates": cands,
                "critical_nets": sorted(critical_set(run)) if (known := critical_classified(run)) else None,
                **({"critical_nets_notice": UNCLASSIFIED}
                   if not known and run.project_files("work")["pcb"].exists() else {})})
    return 0


# Entries of the temp folders that KiCad work outside kai leaves, by name: kai files of older versions
# (kai-pdftext-cache) and copies staged by KiCad library migrations. Specctra sessions of a router run by hand are
# told by content (_temp_trace): other programs keep files named *.ses there too.
TEMP_TRACES = ("kai-*", "kicad_migration_*")


def _temp_trace(p: Path) -> bool:
    name = p.name.lower()
    if any(fnmatch.fnmatch(name, g) for g in TEMP_TRACES):
        return True
    if not name.endswith(".ses") or is_link(p):  # a link is never opened (it could lead anywhere, UNC included)
        return False
    try:
        with open(p, "rb") as fh:
            return fh.read(64).lstrip(b"\xef\xbb\xbf \t\r\n").lower().startswith(b"(session")
    except OSError:  # a folder, or locked
        return False


def _trace(p: Path) -> dict:
    """A leftover's path, size in MB (files below it; links and junctions not followed) and newest change."""
    size, newest = 0, os.lstat(p).st_mtime
    for f in _walk(p):
        try:
            st = os.lstat(f)
        except OSError:  # removed or locked meanwhile
            continue
        size, newest = size + st.st_size, max(newest, st.st_mtime)
    return {"path": str(p), "size_mb": round(size / 2**20, 1),
            "modified": dt.datetime.fromtimestamp(newest).isoformat(timespec="seconds")}


def _no_link_on_the_way(p: Path) -> bool:
    """No component of the absolute path `p` is a link or junction, told by lstat alone: a link's target is never
    opened (a share behind it is never contacted) and an 8.3 short name is no link. A missing component ends the
    check (nothing exists below it); any other error counts as a link."""
    q = Path(p.anchor)
    for part in p.parts[1:]:
        q = q / part
        try:
            if is_link(q):
                return False
        except FileNotFoundError:
            return True
        except OSError:
            return False
    return True


def outside_traces(env=os.environ) -> dict:
    """Leftovers of KiCad work done outside kai, for the user to review; kai never deletes them. Folders in KiCad's
    local data folder other than its version folders (backups made by hand or by agents; kai keeps KiCad's cache in
    .tmp/kicad-cache), Freerouting's own user folder (kai's is tools/freerouting/userdata) and the _temp_trace
    entries of the temp folders (TEMP, TMP and %LOCALAPPDATA%\\Temp; one inside the workbench is kai's own and
    skipped). A UNC, device or relative folder is never touched (path_hazard). A folder reached through a link or
    junction (itself or a folder above it) is not followed either: it is listed in `not_scanned`."""
    found: dict = {"kicad_local": [], "freerouting_user_folder": [], "temp": [], "not_scanned": []}
    local = env.get("LOCALAPPDATA")
    local = Path(local) if local and not path_hazard(local) and os.path.isabs(local) else None

    def unlinked(folder: Path) -> bool:
        if _no_link_on_the_way(folder):
            return True
        if str(folder) not in found["not_scanned"]:
            found["not_scanned"].append(str(folder))
        return False

    def entries(folder: Path, keep) -> list:
        if not unlinked(folder):
            return []
        try:
            names = sorted(folder.iterdir())
        except OSError:  # missing or unreadable
            return []
        out = []
        for p in names:
            with contextlib.suppress(OSError):  # removed meanwhile
                if keep(p):
                    out.append(_trace(p))
        return out
    if local is not None:
        found["kicad_local"] = entries(local / "KiCad", lambda p: not re.fullmatch(r"\d+\.\d+", p.name))
        found["freerouting_user_folder"] = entries(local, lambda p: p.name.lower() == "freerouting")
    temps: dict = {}
    for t in (env.get("TEMP"), env.get("TMP"), local and str(local / "Temp")):
        if (t and not path_hazard(t) and os.path.isabs(t) and unlinked(Path(t)) and os.path.isdir(t)
                and not inside(Path(t), WORKBENCH)):
            temps.setdefault(os.path.normcase(os.path.realpath(t)), Path(t))
    for t in temps.values():
        found["temp"] += entries(t, _temp_trace)
    return found


def _settings_style_valid() -> bool:
    """kai.settings.json's style is absent or valid. A broken one makes every kai start refuse; settings_style
    prints why."""
    try:
        settings_style()
    except SystemExit:
        return False
    return True


def artifacts() -> dict:
    """kai doctor's report of what work left behind: the runs (summary of `kai list`) and outside_traces."""
    runs = list_runs()
    return {
        "runs": {**{k: runs[k] for k in ("runs_dir", "count", "stale_days", "stale", "source_missing", "unmanaged")},
                 "size_mb": round(sum(e.get("size_bytes") or 0 for e in runs["runs"]) / 2**20, 1),
                 "locked": [e["name"] for e in runs["runs"] if (e.get("lock") or {}).get("live")],
                 # a lock left by a process that is gone, or a lock file kai refuses (see `kai list`)
                 "stale_locks": [e["name"] for e in runs["runs"] if e.get("lock") and not e["lock"].get("live")]},
        "outside_workbench": outside_traces(),
        "note": "kai deletes none of these. Runs: details with `kai list`; ask the user, then `kai close`. "
                "Outside the workbench: tell the user; they review and remove what they no longer need."}


def _native_kernel_status(operation: str) -> str:
    from . import core
    try:
        core.native_kernel(operation)
        return "registered"
    except Exception:
        return "absent"


def _package_version() -> str:
    try:
        return importlib.metadata.version("kicad-ai-workbench")
    except importlib.metadata.PackageNotFoundError:
        from . import __version__
        return __version__


def _install_and_paths_info(workbench: Path) -> tuple[dict, dict]:
    from . import core, integrate
    wb = Path(workbench)
    is_checkout = (wb / "pyproject.toml").is_file()
    cli_bin = integrate.launcher_path(wb)
    venv_cli = VENV_SCRIPTS / f"kai{EXE}"
    ps1 = wb / "kai.ps1"
    install = {
        "type": "portable" if core.PORTABLE else "editable-checkout" if is_checkout else "installed-package",
        "workbench": str(wb),
        "cli": str(cli_bin) if core.PORTABLE or cli_bin.is_file() else (
            str(venv_cli) if venv_cli.is_file() else shutil.which("kai")),
        "ps1": str(ps1) if ps1.is_file() else None,
        "python": str(VENV_PY),
    }
    skill_dir = integrate.skill_source_dir(wb)
    happy_root = core.HAPPY
    paths = {
        "skill_dir": str(skill_dir),
        "skill_md": str(skill_dir / "SKILL.md"),
        "skill_references": str(skill_dir / "references"),
        "profiles": str(core.PROFILES),
        "datasheets_seed": str(core.SEED_DS_SOURCES),
        "datasheets_cache": str(core.DS_CACHE),
        "native_kernels": str(core.NATIVE_KERNELS),
        "kicad_happy_root": str(happy_root),
        "kicad_happy_skill": str(happy_root / "skills" / "kicad" / "SKILL.md"),
        "kicad_happy_deep_review": str(happy_root / "skills" / "kicad" / "references" / "deep-review.md"),
        "kicad_happy_datasheets_skill": str(happy_root / "skills" / "datasheets" / "SKILL.md"),
        "kicad_happy_present": (HAPPY_SCRIPTS / "analyze_schematic.py").exists(),
    }
    return install, paths


def _capabilities() -> dict:
    """Only check distribution metadata. No extension imports, network or program launches."""
    from .pcb_aux_worker import VERSION
    out = {}
    for key, package, extra in (("analysis", "kicad-tools", "analysis"), ("png", "cairosvg", "render-cairo"),
                                ("png_fallback", "pymupdf", "render-pymupdf"),
                                ("pdf_text_fallback", "pymupdf", "render-pymupdf")):
        try:
            version = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            version = None
        out[key] = {"package": package, "installed_version": version, "extra": extra,
                    "execution_verified": False}
    out["analysis"]["required_version"] = VERSION
    return out


def cmd_doctor(a) -> int:
    from . import core, integrate, pcb_render
    quick = bool(getattr(a, "quick", False))
    install, paths = _install_and_paths_info(WORKBENCH)
    dr = data_root_info()
    skill_st = integrate.skill_status(WORKBENCH)
    try:
        import pypdf
        pdfshim_status: str | bool = f"pypdf {getattr(pypdf, '__version__', 'installed')}"
    except ImportError:
        pdfshim_status = False
    pdfshim_native_exe = (
        (VENV_SCRIPTS / "kai-pdftotext.exe").is_file()
        if os.name == "nt"
        else bool(shutil.which("pdftotext"))
    )

    checks: dict = {
        "mode": "quick" if quick else "full",
        "version": _package_version(),
        "workbench": str(WORKBENCH),
        "install": install,
        "data_root": dr,
        "paths": paths,
        "settings_style_valid": _settings_style_valid(),
        "kicad_cli": KICAD_CLI.is_file(),
        "kicad_cli_path": str(KICAD_CLI),
        "kicad_python_path": str(KICAD_PY),
        "pdfshim": pdfshim_status,
        "pdfshim_native_exe": pdfshim_native_exe,
        "skill": skill_st,
        "capabilities": _capabilities(),
        "platform": {"system": sys.platform, "durable_jobs": os.name == "nt",
                     "source_apply": os.name == "nt", "native_kernels": os.name == "nt",
                     "user_path": os.name == "nt" and not core.PORTABLE},
    }

    warnings: list[str] = []
    if sys.platform == "linux":
        from .platform_support import LINUX_COMMANDS
        checks["linux_baseline_commands"] = LINUX_COMMANDS
    if os.name == "nt" and pdfshim_status and not pdfshim_native_exe and not shutil.which("pdftotext"):
        warnings.append(
            "native kai-pdftotext.exe launcher is missing in .venv/Scripts; re-run setup.ps1 or "
            "`uv pip install -e .` so deep_review_gate.py can verify datasheet quotes without cmd.exe"
        )
    if dr.get("in_checkout"):
        warnings.append(
            "data_root points inside the Git checkout (legacy layout); set KAI_DATA_ROOT or "
            "move runs/archive outside the checkout to keep private designs separated from Git"
        )
    if not skill_st.get("exists"):
        warnings.append("entry skill source is missing at skills/kicad-verify-route/SKILL.md")
    elif skill_st.get("matches_cli") is False:
        mismatched = ", ".join(skill_st.get("mismatched_hosts") or ["host"])
        warnings.append(
            f"installed global skill ({mismatched}) differs from this CLI's skills/kicad-verify-route; "
            "run `kai integrate install skill --force` or invoke the matching workbench's `kai`"
        )

    if quick:
        checks["warnings"] = warnings
        quick_required = (
            checks["settings_style_valid"],
            checks["kicad_cli"],
            checks["pdfshim"],
            skill_st.get("exists"),
            skill_st.get("matches_cli") is not False,
        )
        ok = all(bool(v) for v in quick_required)
        checks["ok"] = bool(ok)
        print_json(checks)
        return 0 if ok else 1

    checks["settings"] = {"file": core.SETTINGS_FILE.exists(), "path": str(core.SETTINGS_FILE),
                          "kicad_bin": str(KICAD_BIN), "kicad_python": str(KICAD_PY),
                          "java": str(JAVA), "default_style": SETTINGS.get("style")}
    from .kicad_backend import get_backend
    try:
        ver = get_backend().version(timeout=120, runner=run_cmd)
        checks["kicad_python_pcbnew"] = ver.stdout.strip() if ver.returncode == 0 else False
    except OSError:
        checks["kicad_python_pcbnew"] = False
    cfg = ensure_kicad_config() / KICAD_SETTINGS_VERSION
    checks["isolated_kicad_config"] = {"path": str(cfg),
                                       "global_tables": sorted(p.name for p in cfg.glob("*-lib-table"))}

    try:
        versions = tool_versions()
    except OSError:
        versions = {}
        warnings.append("Could not launch a version probe. Check the configured tools and permissions.")
    checks["versions"] = versions
    if sys.platform == "linux":
        from .platform_support import kicad_10_0
        checks["kicad_10_0"] = (kicad_10_0(versions.get("kicad_cli"))
                                and kicad_10_0(checks["kicad_python_pcbnew"] or None))
        if not checks["kicad_10_0"]:
            warnings.append("Linux requires KiCad 10.0.x for both kicad-cli and Python pcbnew. "
                            "Check KAI_KICAD_BIN and KAI_KICAD_PYTHON.")
    png_backend = pcb_render.available_png_renderer()
    checks["optional"] = {
        "freerouting_jar": True if (FREEROUTING_JAR.exists() and Path(JAVA).exists()) else "absent",
        "kicad_happy": True if (HAPPY_SCRIPTS / "analyze_schematic.py").exists() else "absent",
        "native_geodesic": _native_kernel_status("geodesic"),
        "native_route": _native_kernel_status("route"),
        "png_renderer": png_backend or "absent",
        "analysis_kicad_tools": versions.get("kicad_tools") or "absent",
    }
    if os.name == "nt" and checks["optional"]["native_route"] == "absent":
        warnings.append("native grid router kernel is absent (optional; run `setup.ps1 -WithNative` with MSVC x64)")
    checks["warnings"] = warnings
    checks["artifacts"] = artifacts()  # reported, never judged or deleted

    core_required = (
        checks["settings_style_valid"],
        checks["kicad_cli"],
        checks["kicad_python_pcbnew"],
        checks.get("kicad_10_0", True),
        checks["pdfshim"],
        checks["isolated_kicad_config"],
        skill_st.get("exists"),
    )
    ok = all(bool(v) for v in core_required)
    checks["ok"] = bool(ok)
    print_json(checks)
    return 0 if ok else 1
