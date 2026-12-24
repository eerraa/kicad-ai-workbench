"""`kai export`: manufacturing outputs as thin recipes over the `kai cli` runner.

Each export goes to a new <run>/exports/<label>/ (never overwritten) with a manifest.json recording the
commands, the kicad-cli version, every output file's SHA-256, the SHA-256 of the work project files it was
made from, the gate, the latest final verdict and a release_status: VERIFIED only when the schematic gate
is PASS, the latest `kai final` verdict is PASS, the work files are those that final checked (it records their
SHA-256), no event that changes work/, the gate or the profile came after it and every export step succeeded;
otherwise UNVERIFIED EXPERIMENT (AGENTS.md rule 4).

Coordinates: gerbers follow the board's plot settings, so drill and position files use the drill/place file
(aux) origin exactly when the board's plot settings say `useauxorigin`. Gerbers and the PCB PDF refill zones in
memory first (--check-zones): kai never refills the stored fills, and the work board is not saved.
"""
from __future__ import annotations

import contextlib
import csv
import datetime as dt
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from .core import KICAD_CLI, LABEL_RE, die, inside_unlinked, now, path_hazard, print_json, read_json, remove_file, \
    remove_tree, run_cmd, sha256_file, write_json
from .run import Run, _sheet_refs, _walk, read_journal
from .edit import WIN_DEVICE_RE
from .kicli import Refused, execute, plan

KINDS = ("gerbers", "pos", "bom", "sch-pdf", "pcb-pdf", "step", "jlcpcb")
VERIFIED, UNVERIFIED = "VERIFIED", "UNVERIFIED EXPERIMENT"
LEGACY_UNBOUND = "LEGACY_UNBOUND"
VERIFIED_SCOPE = {
    "proves": [
        "schematic sheets, project ERC settings, and required review evidence match the SHA-256 hashes bound at gate PASS",
        "latest kai final verdict is PASS against unchanged work files",
        "no work-changing or state-changing journal event occurred after the latest final",
        "every export step completed without errors and without modifying work files",
    ],
    "does_not_prove": [
        "functional circuit correctness, physical bench qualification, or electrical safety",
        "independent human authorship of CLI --reason or --approval strings (audit trail only)",
        "JLCPCB 3D placement correctness unless rotations and asymmetric offsets are explicitly verified",
    ],
}
# Review evidence files bound when `kai gate --status PASS` is recorded; changing any invalidates PASS.
GATE_EVIDENCE_FILES = (
    "reports/erc-work.json",
    "analysis/deep_review.json",
    "reports/deep-review-summary.json",
)
# Verified KiCad 10 -> JLCPCB SMT rotation correction rules (first match wins against footprint name or full FPID).
# Audited directly against KiCad 10 standard libraries + JLCPCB CPL zero-orientation:
# - Chip passives (R/C/L), 2-pin SMD LEDs (LED_0402..1206), and 2-pin SMD diodes (D_SOD-*, D_SMA/B/C, D_MiniMELF)
#   already place Pin 1 (Cathode for LED/diode) at -X (left), matching JLCPCB 0 deg (offset = 0 deg).
# - Polarized electrolytic/tantalum capacitors and SOT-23/223/323/353/363/143/89 packages require +180 deg.
# - Dual/quad-row ICs (SOIC, SOP except 4/18, TSSOP, HTSSOP, SSOP, MSOP, VSSOP, QFN/UQFN/WQFN/VQFN, LQFP, TQFP,
#   DFN/UDFN, USON/VSON/WSON, SOT-563, SOT-583) have Pin 1 at top-left in KiCad 10 and require +270 deg CCW.
# - Vendor-prefixed packages (e.g. ST_QFN-2L_*, Texas_VQFN-RHL-*, Winbond_USON-*) are intentionally NOT
#   blanket-matched because vendor Pin 1 / reel zero-orientation varies (e.g. ST_QFN-2L is a 2-pad diode with
#   Pin 1 at (-0.525, 0), not a 270 deg quad IC); pin those explicitly via --rotations or profile jlcpcb.rotations.
# Any placed component not matching an active rule is exported with 0 deg offset AND flagged in
# manifest["jlcpcb"]["unverified_rotations"] for visual verification in JLCPCB's 3D placement viewer.
DEFAULT_JLCPCB_ROTATIONS = (
    {"pattern": r"^(?:R|C|L)_(?:0201|0402|0603|0805|1206|1210|2010|2512)_", "offset_deg": 0.0, "source": "builtin"},
    {"pattern": r"^LED_(?:0402|0603|0805|1206)_", "offset_deg": 0.0, "source": "builtin"},
    {"pattern": r"^D_(?:SOD-123F?|SOD-323F?|SOD-523|SMA|SMB|SMC|MiniMELF)(?:$|_|-)", "offset_deg": 0.0, "source": "builtin"},
    {"pattern": r"^(?:CP_EIA-|CP_Elec_|C_Elec_)", "offset_deg": 180.0, "source": "builtin"},
    {"pattern": r"^(?:(?:D_|T)?SOT-23|SOT-(?:89|143|223|323|353|363)|SC-74-6)(?:$|_|-)", "offset_deg": 180.0, "source": "builtin"},
    {"pattern": r"^(?:SOIC|TSSOP|HTSSOP|SSOP|MSOP|VSSOP|(?:U|W|V)?QFN|LQFP|TQFP|U?DFN|(?:U|V|W)SON|SOT-(?:563|583))(?:$|_|-)", "offset_deg": 270.0, "source": "builtin"},
    {"pattern": r"^SOP-(?!4_|18_)", "offset_deg": 270.0, "source": "builtin"},
)
# SMT footprints whose pad bounding-box center deviates more than this threshold from the footprint origin
# without an explicit XY offset rule are flagged in manifest["jlcpcb"]["unverified_positions"].
ASYMMETRIC_ORIGIN_THRESHOLD_MM = 0.5
# Journal events that change work/ (a final before them no longer describes the files exported).
WORK_CHANGING = ("accept", "optimize-accept", "manual-edit", "rollback", "bench-prep", "rules-refresh")
# Events after which the latest final no longer describes the run's verified state.
STATE_CHANGING = ("gate", "profile")
_COPPER = re.compile(r'\(\s*\d+\s+"((?:F|B|In\d+)\.Cu)"\s')
_USE_AUX = re.compile(r"\(\s*useauxorigin\s+(yes|no|true|false)\s*\)")
_AUX_AXIS = re.compile(
    r"\(\s*aux_axis_origin\s+(-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s+(-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*\)"
)


def _extract_sexpr_block(text: str, head: str) -> str | None:
    """Return the first balanced `(<head> ...)` s-expression block in `text`, skipping quoted strings."""
    n = len(text)
    in_str = False
    esc = False
    i = 0
    target = "(" + head
    tlen = len(target)
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            i += 1
            continue
        if ch == "(" and text.startswith(target, i) and (i + tlen == n or text[i + tlen] in " \t\r\n()"):
            depth = 0
            j = i
            s_in = False
            s_esc = False
            while j < n:
                c = text[j]
                if s_in:
                    if s_esc:
                        s_esc = False
                    elif c == "\\":
                        s_esc = True
                    elif c == '"':
                        s_in = False
                else:
                    if c == '"':
                        s_in = True
                    elif c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            return text[i:j + 1]
                j += 1
            return None
        i += 1
    return None


def board_origin(pcb: Path) -> dict:
    """The coordinate origin the board's plot settings give its Gerbers: the drill/place file (aux) origin
    when (pcbplotparams (useauxorigin yes)), else absolute (KiCad's default when the setting is absent)."""
    text = pcb.read_text(encoding="utf-8", errors="replace")
    setup_block = _extract_sexpr_block(text, "setup") or ""
    plot_block = _extract_sexpr_block(setup_block, "pcbplotparams") or _extract_sexpr_block(text, "pcbplotparams") or ""
    use = _USE_AUX.search(plot_block)
    aux = bool(use) and use.group(1) in ("yes", "true")
    axis = _AUX_AXIS.search(setup_block) if setup_block else _AUX_AXIS.search(text)
    return {"used": "drill/place file origin" if aux else "absolute", "use_aux_origin": aux,
            "aux_axis_origin": [float(axis.group(1)), float(axis.group(2))] if axis else None,
            "from": "useauxorigin in the work board's plot settings (pcbplotparams)"}


def _copper_layers(pcb: Path) -> list[str]:
    """Copper layers of the board's layer table, top to bottom."""
    text = pcb.read_text(encoding="utf-8", errors="replace")
    layers_block = _extract_sexpr_block(text, "layers") or text
    names = set(_COPPER.findall(layers_block))
    inner = sorted((n for n in names if n.startswith("In")), key=lambda n: int(n[2:-3]))
    return [n for n in ("F.Cu",) if n in names] + inner + [n for n in ("B.Cu",) if n in names]


ZONES_NOTE = ("zones are refilled in memory before plotting (--check-zones; kai never refills the stored fills, "
              "and the work board is not saved)")


def recipe(run: Run, kind: str, out: Path) -> tuple[list[list[str]], list[str], dict | None]:
    """(kicad-cli argument lists, notes, coordinate origin) for one export kind writing into `out`."""
    pf = run.project_files("work")
    name, pcb, sch, o = run.meta["project_name"], str(pf["pcb"]), str(pf["sch"]), str(out)
    if kind in ("gerbers", "pos", "jlcpcb"):
        origin = board_origin(pf["pcb"])
        aux = origin["use_aux_origin"]
    if kind == "jlcpcb":
        gerber_dir = out / "gerbers"
        copper = _copper_layers(pf["pcb"]) or ["F.Cu", "B.Cu"]
        jlc_layers = [*copper, "F.Paste", "B.Paste", "F.Silkscreen", "B.Silkscreen", "F.Mask", "B.Mask", "Edge.Cuts"]
        return ([
            ["pcb", "export", "gerbers", "--check-zones", "--subtract-soldermask", "--no-protel-ext",
             *(["--use-drill-file-origin"] if aux else []), "-l", ",".join(jlc_layers),
             "-o", str(gerber_dir) + os.sep, pcb],
            ["pcb", "export", "drill", "--excellon-separate-th", "--drill-origin", "plot" if aux else "absolute",
             "-o", str(gerber_dir) + os.sep, pcb],
            ["pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both", "--smd-only",
             "--exclude-dnp", *(["--use-drill-file-origin"] if aux else []), "-o", str(out / "_raw-pos.csv"), pcb],
            ["sch", "export", "netlist", "--format", "kicadxml", "-o", str(out / "_raw-netlist.xml"), sch],
        ], [
            "JLCPCB fabrication + SMT assembly bundle: gerbers+drill zip, BOM CSV, and SMT-only CPL CSV",
            f"gerbers explicitly plot required JLCPCB layers ({', '.join(jlc_layers)})",
            ZONES_NOTE,
            f"gerbers, drill, and CPL all use the {origin['used']} (board plot setting useauxorigin)",
            "BOM excludes DNP, exclude_from_bom, exclude_from_board, and board_only footprints",
            "CPL includes SMT footprints only (--smd-only) and excludes DNP, exclude_from_pos_files, "
            "exclude_from_board, and board_only footprints; any unverified rotation forces UNVERIFIED EXPERIMENT",
        ], origin)
    if kind == "gerbers":
        return ([["pcb", "export", "gerbers", "--board-plot-params", "--check-zones", "-o", o + os.sep, pcb],
                 ["pcb", "export", "drill", "--excellon-separate-th", "--drill-origin", "plot" if aux else "absolute",
                  "-o", o + os.sep, pcb]],
                ["gerbers use the board's own plot settings (--board-plot-params; its output folder is replaced "
                 "by this export folder)", ZONES_NOTE,
                 f"drill origin: {origin['used']}, as the gerbers (board plot setting useauxorigin)",
                 "drill: kicad-cli 10 cannot read the board's drill settings; excellon, mm, decimal, separate "
                 "PTH/NPTH files (kicad-cli defaults otherwise)"], origin)
    if kind == "pos":
        return [["pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both",
                 *(["--use-drill-file-origin"] if aux else []), "-o", str(out / f"{name}-pos.csv"), pcb]], \
            [f"positions relative to the {origin['used']}, as the board's gerbers (plot setting useauxorigin)"], \
            origin
    if kind == "bom":
        return [["sch", "export", "bom", "--group-by", "Value,Footprint", "-o", str(out / f"{name}-bom.csv"), sch]], \
            ["BOM: kicad-cli default fields, grouped by value and footprint"], None
    if kind == "sch-pdf":
        return [["sch", "export", "pdf", "-o", str(out / f"{name}-schematic.pdf"), sch]], [], None
    if kind == "pcb-pdf":
        layers = _copper_layers(pf["pcb"]) + ["F.Silkscreen", "B.Silkscreen", "F.Fab", "B.Fab"]
        return [["pcb", "export", "pdf", "--mode-multipage", "--check-zones", "-l", ",".join(layers), "--cl",
                 "Edge.Cuts", "-o", str(out / f"{name}-pcb.pdf"), pcb]], \
            [f"one page per layer ({', '.join(layers)}), board outline on every page", ZONES_NOTE], None
    return [["pcb", "export", "step", "--subst-models", "-o", str(out / f"{name}.step"), pcb]], [], None


def _invalidates(e: dict) -> bool:
    ev = e.get("event")
    return ev in WORK_CHANGING or ev in STATE_CHANGING or (ev == "cli" and bool(e.get("project_files_changed")))


def _flat(wf) -> dict | None:
    """{path: sha256} of a work_files() record; None when there is no usable record."""
    if not isinstance(wf, dict):
        return None
    entries = [wf.get("pcb"), wf.get("pro"), wf.get("dru"), *(wf.get("schematic_sheets") or [])]
    flat = {e["path"]: e.get("sha256") for e in entries if isinstance(e, dict) and isinstance(e.get("path"), str)}
    return flat or None


def _evidence_digest(run: Run, rel: str) -> str | None:
    """Stable SHA-256 digest of a gate-bound review evidence file (ignoring volatile ERC runtime seconds)."""
    p = run.path / rel
    if not inside_unlinked(p, run.path) or not p.is_file():
        return None
    return evidence_file_digest(p, rel)


def evidence_file_digest(p: Path, rel: str) -> str:
    """Use the same stable ERC hash for live files and isolated review packets."""
    if rel == "reports/erc-work.json":
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return sha256_file(p)
        if isinstance(data, dict):
            canonical = {k: v for k, v in data.items() if k != "seconds"}
            blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            return hashlib.sha256(blob).hexdigest()
    return sha256_file(p)


def gate_binding(run: Run, *, current_work: dict | None = None) -> dict:
    """Snapshot schematic sheet hashes, project ERC settings hash, and review evidence hashes bound to PASS."""
    from .schematic import erc_settings_fingerprint
    wf = work_files(run) if current_work is None else current_work
    outside_set = set(wf.get("outside_work") or [])
    sheets = {
        e["path"]: e.get("sha256")
        for e in (wf.get("schematic_sheets") or [])
        if isinstance(e, dict) and isinstance(e.get("path"), str)
    }
    missing_sheets = sorted(k for k, v in sheets.items() if v is None and k not in outside_set)
    pf = run.project_files("work")
    pro = pf["pro"]
    erc_cfg_sha = (
        erc_settings_fingerprint(pro)["sha256"]
        if inside_unlinked(pro, run.tree("work")) and pro.is_file()
        else None
    )
    evidence = {rel: _evidence_digest(run, rel) for rel in GATE_EVIDENCE_FILES}
    return {
        **({"review_plan": run.meta["review_plan"]} if "review_plan" in run.meta else {}),
        "schematic_sheets": dict(sorted(sheets.items())),
        "outside_work": list(wf.get("outside_work") or []),
        "missing_sheets": missing_sheets,
        "erc_settings_sha256": erc_cfg_sha,
        "evidence": evidence,
    }


def review_bound_inputs(run: Run, *, current_work: dict | None = None) -> dict:
    """Input provenance snapshot recorded by `kai review-merge` and verified by `kai gate --status PASS`."""
    b = gate_binding(run, current_work=current_work)
    return {
        "schematic_sheets": b["schematic_sheets"],
        "erc_settings_sha256": b["erc_settings_sha256"],
        "erc_work_sha256": b["evidence"].get("reports/erc-work.json"),
        "deep_review_sha256": b["evidence"].get("analysis/deep_review.json"),
    }


def _valid_bound_payload(bound) -> bool:
    if not isinstance(bound, dict):
        return False
    sheets = bound.get("schematic_sheets")
    if not isinstance(sheets, dict) or not sheets:
        return False
    if not all(isinstance(k, str) and isinstance(v, str) and bool(v) for k, v in sheets.items()):
        return False
    evidence = bound.get("evidence")
    if not isinstance(evidence, dict):
        return False
    if not all(rel in evidence and isinstance(evidence[rel], str) and bool(evidence[rel])
               for rel in GATE_EVIDENCE_FILES):
        return False
    if not all(isinstance(k, str) and isinstance(v, str) and bool(v) for k, v in evidence.items()):
        return False
    outside = bound.get("outside_work", [])
    if not isinstance(outside, list) or not all(isinstance(x, str) for x in outside):
        return False
    if "erc_settings_sha256" in bound and not (bound["erc_settings_sha256"] is None or isinstance(bound["erc_settings_sha256"], str)):
        return False
    return True


def gate_integrity(run: Run, *, current_work: dict | None = None) -> dict:
    """Verify whether a recorded `PASS` schematic gate still matches current schematic sheets & review evidence.

    Legacy runs with `gate.status == "PASS"` and absent/null `"bound"` remain readable but are classified as
    `LEGACY_UNBOUND` (never valid for `VERIFIED` manufacturing release). Any `PASS` with a present `"bound"`
    payload is strictly validated (malformed payloads or missing required evidence fail closed as `INVALIDATED`)
    and automatically invalidated whenever a schematic sheet, ERC project settings, or review evidence file
    changes, goes missing, or resolves outside `work/`.
    """
    gate = run.meta.get("gate")
    if not isinstance(gate, dict):
        gate = {}
    recorded = gate.get("status") or "UNSET"
    has_bound = "bound" in gate and gate["bound"] is not None
    bound = gate.get("bound")
    if recorded != "PASS":
        return {"status": recorded, "recorded_status": recorded, "valid": False,
                "invalidated": False, "reasons": [], "bound": bound}
    latched = gate.get("invalidated")
    latched_reasons: list[str] = []
    if isinstance(latched, dict):
        raw_r = latched.get("reasons")
        if isinstance(raw_r, list) and all(isinstance(x, str) for x in raw_r) and raw_r:
            latched_reasons = list(raw_r)
        else:
            latched_reasons = ["schematic gate PASS was previously invalidated"]
    elif latched is not None:
        latched_reasons = ["schematic gate PASS was previously invalidated"]
    if not has_bound:
        if latched_reasons:
            return {"status": "INVALIDATED", "recorded_status": "PASS", "valid": False,
                    "invalidated": True, "reasons": latched_reasons, "bound": None}
        return {"status": LEGACY_UNBOUND, "recorded_status": "PASS", "valid": False,
                "invalidated": False,
                "reasons": ["legacy schematic gate PASS has no hash binding; re-verify and re-run `kai gate --status PASS`"],
                "bound": None}
    if not _valid_bound_payload(bound):
        return {"status": "INVALIDATED", "recorded_status": "PASS", "valid": False,
                "invalidated": True, "reasons": ["malformed gate binding in run.json"], "bound": bound}
    live = gate_binding(run, current_work=current_work)
    reasons: list[str] = list(latched_reasons)
    if "review_plan" in bound or "review_plan" in live:
        from .review_plan import status
        plan = status(run)
        if live.get("review_plan") != bound.get("review_plan") or not plan:
            reasons.append("review plan changed or missing since gate PASS")
        elif not plan["complete"]:
            reasons.append(f"review plan {plan['state']}: {plan['reasons']}")
    if live["outside_work"]:
        reasons.append(f"schematic sheets resolve outside work/: {', '.join(live['outside_work'])}")
    if live["missing_sheets"]:
        reasons.append(f"referenced schematic sheet(s) missing in work/: {', '.join(live['missing_sheets'])}")
    old_sheets = bound["schematic_sheets"]
    new_sheets = live["schematic_sheets"]
    changed_sheets = sorted(k for k in set(old_sheets) | set(new_sheets) if old_sheets.get(k) != new_sheets.get(k))
    if changed_sheets:
        reasons.append(f"schematic sheets changed since gate PASS ({', '.join(changed_sheets)})")
    if "erc_settings_sha256" in bound and bound["erc_settings_sha256"] != live["erc_settings_sha256"]:
        reasons.append("project ERC settings changed since gate PASS")
    old_ev = bound["evidence"]
    new_ev = live["evidence"]
    changed_ev = sorted(k for k in set(old_ev) | set(new_ev) if old_ev.get(k) != new_ev.get(k))
    if changed_ev:
        reasons.append(f"review evidence changed since gate PASS ({', '.join(changed_ev)})")
    reasons = list(dict.fromkeys(reasons))
    if reasons:
        return {"status": "INVALIDATED", "recorded_status": "PASS", "valid": False,
                "invalidated": True, "reasons": reasons, "bound": bound}
    return {"status": "PASS", "recorded_status": "PASS", "valid": True,
            "invalidated": False, "reasons": [], "bound": bound}


def _library_changes(run: Run, final: dict) -> tuple[list, list]:
    """(reasons, notes): libraries, library tables and drawing sheets of work/ that differ from those the final
    checked, and libraries outside the run that changed since. The latter are shared or KiCad's own: only noted."""
    from .check_inputs import external_libraries, run_manifest
    from .source_apply import work_snapshot

    def libraries(files):
        return {p: h for p, h in files.items() if p.lower() in read or p.lower().endswith(
            (".kicad_mod", ".kicad_sym", ".kicad_wks", "/fp-lib-table", "/sym-lib-table"))}
    checked = final.get("source_apply_work_files")
    if not isinstance(checked, dict):
        return ["reports/final.json records no library hashes (an older kai final): run kai final again"], []
    try:
        # Other files the checks read, such as nested library tables; the design files are compared by the caller.
        read = {p.lower() for operation in ("drc", "erc") for p in run_manifest(run, operation)["files"]
                if not p.lower().endswith((".kicad_pcb", ".kicad_sch", ".kicad_pro", ".kicad_dru"))}
        old, new = libraries(checked), libraries(work_snapshot(run))
    except (OSError, ValueError) as exc:
        return [f"work libraries cannot be compared with those the latest final checked: {exc}"], []
    changed = sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))
    reasons = [f"libraries, library tables or drawing sheets of work/ differ from those the latest final checked ({', '.join(changed[:10])}"
               f"{', ...' if len(changed) > 10 else ''}): run kai final again"] if changed else []
    before = final.get("external_libraries")
    if not isinstance(before, dict):
        return reasons, []
    now_ = external_libraries(run)
    outside = sorted(k for k in set(before) | set(now_) if before.get(k) != now_.get(k))
    return reasons, [f"libraries outside the run changed since the latest final: {', '.join(outside)}"] if outside else []


def release_status(run: Run, current: dict) -> dict:
    """VERIFIED or UNVERIFIED EXPERIMENT (with reasons) for exporting the work files `current` (work_files())."""
    gate = run.meta.get("gate") or {}
    gi = gate_integrity(run, current_work=current)
    final = read_json(run.reports / "final.json") or {}
    verdict = final.get("verdict") or {}
    reasons, notes = [], []
    if gi["invalidated"]:
        reasons.append(f"schematic gate PASS invalidated ({'; '.join(gi['reasons'])}): re-verify and re-run "
                       "kai gate --status PASS")
    elif gi["status"] == LEGACY_UNBOUND:
        reasons.append("schematic gate PASS is LEGACY_UNBOUND (no hash binding): re-verify and re-run "
                       "kai gate --status PASS")
    elif gi["status"] != "PASS":
        reasons.append(f"schematic gate is {gi['status'] or 'UNSET'}, not PASS")
    events = read_journal(run.path)
    last = max((i for i, e in enumerate(events) if e.get("event") == "final"), default=None)
    if last is None:
        reasons.append("kai final has not been run")
    else:
        if events[last].get("verdict") != "PASS" or verdict.get("status") != "PASS":
            reasons.append(f"latest final verdict is {events[last].get('verdict') or 'missing'} (reports/final.json: "
                           f"{verdict.get('status') or 'missing'}), not PASS")
        later = [e["event"] for e in events[last + 1:] if _invalidates(e)]
        if later:
            reasons.append(f"changed after the latest final ({', '.join(later)}): run kai final again")
        recorded, now_ = _flat(final.get("work_files")), _flat(current)
        if recorded is None:
            reasons.append("reports/final.json records no work-file hashes (an older kai final): run kai final again")
        elif changed := sorted(k for k in set(recorded) | set(now_ or {}) if recorded.get(k) != (now_ or {}).get(k)):
            reasons.append(f"work files differ from those the latest final checked ({', '.join(changed)}): run kai "
                           "final again")
        if recorded is not None:
            changes, notes = _library_changes(run, final)
            reasons += changes
    if current.get("outside_work"):
        reasons.append(f"project files resolve outside work/ or through a link ({', '.join(current['outside_work'])})"
                       ": the export may not be made from the run's files")
    outside_set = set(current.get("outside_work") or [])
    missing_sheets = sorted(
        e["path"] for e in (current.get("schematic_sheets") or [])
        if isinstance(e, dict) and isinstance(e.get("path"), str) and e.get("sha256") is None
        and e["path"] not in outside_set
    )
    if missing_sheets:
        reasons.append(f"referenced schematic sheet(s) missing in work/: {', '.join(missing_sheets)}")
    if run.work_pcb_unjournaled():
        reasons.append("work PCB changed outside kai since kai last recorded it")
    gate_out = {"status": gi["status"], "reason": gate.get("reason"), "at": gate.get("at")}
    if gi["invalidated"]:
        gate_out["recorded_status"] = gi["recorded_status"]
        gate_out["invalidated_reasons"] = gi["reasons"]
    elif gi["status"] == LEGACY_UNBOUND:
        gate_out["recorded_status"] = gi["recorded_status"]
    return {"release_status": UNVERIFIED if reasons else VERIFIED, "release_reasons": reasons,
            "release_notes": notes, "verified_scope": VERIFIED_SCOPE,
            "gate": gate_out,
            "final_verdict": {"status": verdict.get("status"), "at": final.get("at"),
                              "reasons": verdict.get("reasons", [])} if final else None}


def work_files(run: Run) -> dict:
    """SHA-256 (None when absent) of the work board, project, rules and every schematic sheet. Only files
    inside work/ with no link on the way are hashed; others are listed in outside_work."""
    pf, work = run.project_files("work"), run.tree("work")
    outside = []

    def entry(p: Path) -> dict:
        if not inside_unlinked(p, work):
            outside.append(str(p))
            return {"path": str(p), "sha256": None}
        return {"path": p.relative_to(work).as_posix(), "sha256": sha256_file(p) if p.is_file() else None}
    sheets = [pf["sch"], *_sheet_refs(pf["dir"], pf["sch"], set(), work)]
    return {"pcb": entry(pf["pcb"]), "pro": entry(pf["pro"]), "dru": entry(pf["pro"].with_suffix(".kicad_dru")),
            "schematic_sheets": [entry(s) for s in dict.fromkeys(sheets)], "outside_work": outside}


def _natural_ref_key(ref: str) -> tuple:
    return tuple(int(tok) if tok.isdigit() else tok.casefold() for tok in re.split(r"(\d+)", ref))


def _norm_deg(deg: float) -> float:
    v = round(deg % 360.0, 2) % 360.0
    return 0.0 if v == 0.0 else v


def _apply_jlcpcb_xy_offset(
    pos_x: float,
    pos_y: float,
    raw_rot: float,
    layer: str,
    offset_x_mm: float,
    offset_y_mm: float,
) -> tuple[float, float, float, float]:
    """Transform component-local Y-up offset `(offset_x_mm, offset_y_mm)` into CPL board coordinates.

    Local frame convention (matches Gerber/CPL Y-up coordinates and Fabrication Toolkit Delta X/Y):
    when viewed from above on Top (`F.Cu`) at `0 deg`, `+X` points right and `+Y` points up.
    - Top (`F.Cu`): rotate by `+raw_rot` CCW -> `(dx*cos - dy*sin, dx*sin + dy*cos)`
    - Bottom (`B.Cu`, KiCad X-axis mirror at 0 deg + rotation by `raw_rot`): `(dx*cos + dy*sin, dx*sin - dy*cos)`
    """
    if offset_x_mm == 0.0 and offset_y_mm == 0.0:
        return pos_x, pos_y, 0.0, 0.0
    rad = math.radians(raw_rot)
    c, s = math.cos(rad), math.sin(rad)
    if layer == "Bottom":
        dx = offset_x_mm * c + offset_y_mm * s
        dy = offset_x_mm * s - offset_y_mm * c
    else:
        dx = offset_x_mm * c - offset_y_mm * s
        dy = offset_x_mm * s + offset_y_mm * c
    return pos_x + dx, pos_y + dy, dx, dy


def _suggest_jlcpcb_local_offset(
    fp_pos: list[float],
    pad_bbox_center: list[float],
    raw_rot: float,
    layer: str,
) -> list[float]:
    """Invert `_apply_jlcpcb_xy_offset` to suggest local `(offset_x_mm, offset_y_mm)` from board coords."""
    # Convert KiCad board-space delta (Y-down) into Gerber/CPL board delta (Y-up).
    bdx = float(pad_bbox_center[0]) - float(fp_pos[0])
    bdy = -(float(pad_bbox_center[1]) - float(fp_pos[1]))
    rad = math.radians(raw_rot)
    c, s = math.cos(rad), math.sin(rad)
    if layer == "Bottom":
        lx = bdx * c + bdy * s
        ly = bdx * s - bdy * c
    else:
        lx = bdx * c + bdy * s
        ly = -bdx * s + bdy * c
    lx_r = round(lx, 4)
    ly_r = round(ly, 4)
    return [0.0 if lx_r == 0.0 else lx_r, 0.0 if ly_r == 0.0 else ly_r]


def _validate_rotation_rules(entries, source: str) -> list[dict]:
    if entries is None:
        return []
    if isinstance(entries, dict):
        entries = [
            {"pattern": k, **v} if isinstance(v, dict) else {"pattern": k, "offset_deg": v}
            for k, v in entries.items()
        ]
    if not isinstance(entries, list):
        die(f"{source} rotation rules must be a JSON list of {{pattern, offset_deg}} or {{pattern: offset_deg}} map")
    out: list[dict] = []
    for i, item in enumerate(entries):
        if not isinstance(item, dict) or not isinstance(item.get("pattern"), str) or not item["pattern"]:
            die(f"{source}[{i}]: expected non-empty string 'pattern'")
        try:
            compiled = re.compile(item["pattern"])
        except re.error as exc:
            die(f"{source}[{i}]: invalid regex {item['pattern']!r}: {exc}")
        off = item.get("offset_deg")
        if isinstance(off, bool) or not isinstance(off, (int, float)) or not math.isfinite(off):
            die(f"{source}[{i}]: expected finite numeric 'offset_deg'")
        has_explicit_bottom = "bottom_offset_deg" in item
        boff = item.get("bottom_offset_deg", off)
        if isinstance(boff, bool) or not isinstance(boff, (int, float)) or not math.isfinite(boff):
            die(f"{source}[{i}]: expected finite numeric 'bottom_offset_deg'")
        bmirror = item.get("bottom_mirror", True)
        if not isinstance(bmirror, bool):
            die(f"{source}[{i}]: expected boolean 'bottom_mirror'")
        has_explicit_xy = ("offset_x_mm" in item) or ("offset_y_mm" in item)
        ox = item.get("offset_x_mm", 0.0)
        if isinstance(ox, bool) or not isinstance(ox, (int, float)) or not math.isfinite(ox):
            die(f"{source}[{i}]: expected finite numeric 'offset_x_mm'")
        oy = item.get("offset_y_mm", 0.0)
        if isinstance(oy, bool) or not isinstance(oy, (int, float)) or not math.isfinite(oy):
            die(f"{source}[{i}]: expected finite numeric 'offset_y_mm'")
        out.append({"pattern": item["pattern"], "compiled": compiled, "offset_deg": float(off),
                    "bottom_offset_deg": float(boff), "bottom_mirror": bmirror,
                    "explicit_bottom": has_explicit_bottom,
                    "offset_x_mm": float(ox), "offset_y_mm": float(oy),
                    "explicit_xy": has_explicit_xy,
                    "source": item.get("source", source)})
    return out


def _load_jlcpcb_rotations(run: Run, cli_path: str | None) -> list[dict]:
    from .profiles import run_profile
    rules: list[dict] = []
    if cli_path is not None:
        if path_hazard(cli_path):
            die(f"--rotations refused: unsafe path {cli_path!r}")
        p = Path(cli_path)
        if not p.is_absolute():
            p = run.path / p
        if not inside_unlinked(p, run.path) or not p.is_file():
            die(f"--rotations must name a plain JSON file inside the run: {cli_path!r}")
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            die(f"--rotations unreadable JSON ({p}): {exc}")
        if isinstance(raw, dict) and "rotations" in raw:
            raw = raw["rotations"]
        rules.extend(_validate_rotation_rules(raw, f"cli:{p.name}"))
    prof_jlcpcb = (run_profile(run) or {}).get("jlcpcb")
    if isinstance(prof_jlcpcb, dict) and "rotations" in prof_jlcpcb:
        rules.extend(_validate_rotation_rules(prof_jlcpcb["rotations"], "profile"))
    rules.extend(_validate_rotation_rules(list(DEFAULT_JLCPCB_ROTATIONS), "builtin"))
    return rules


def _match_rotation(fpid: str, package: str, rules: list[dict]) -> dict | None:
    short_fp = fpid.split(":", 1)[1] if ":" in fpid else fpid
    candidates = [c for c in (short_fp, fpid, package) if c]
    for rule in rules:
        rx = rule["compiled"]
        if any(rx.search(c) for c in candidates):
            return rule
    return None


def _lookup_lcsc(comp: dict) -> str:
    from .schematic import lookup_lcsc
    return comp.get("lcsc") or lookup_lcsc(comp.get("fields"), comp.get("properties"))


def _pos_warn_label(item: dict) -> str:
    off = item.get("origin_offset_mm")
    return f"{item['ref']} (empty copper envelope)" if off is None else f"{item['ref']} ({off} mm)"


def _build_jlcpcb_bundle(run: Run, out: Path, origin: dict, rotation_rules: list[dict],
                         timeout: float, *, smd_only_bom: bool = False) -> tuple[dict, list[str]]:
    """Package gerbers+drill zip, JLCPCB BOM CSV, and JLCPCB CPL CSV from the exported staging files."""
    from . import pcb_io, schematic
    from .kicad_backend import get_backend

    pf = run.project_files("work")
    name = run.meta["project_name"]
    gerber_dir = out / "gerbers"
    raw_pos = out / "_raw-pos.csv"
    raw_xml = out / "_raw-netlist.xml"
    zip_path = out / f"{name}-jlcpcb-gerbers.zip"
    bom_path = out / f"{name}-jlcpcb-bom.csv"
    cpl_path = out / f"{name}-jlcpcb-cpl.csv"

    # 1. Validate required JLCPCB Gerber layers and create deterministic Gerber + Drill zip.
    gerber_files = sorted(_walk(gerber_dir), key=lambda f: f.relative_to(gerber_dir).as_posix())
    if not gerber_files:
        raise ValueError("gerber/drill staging folder is empty")
    expected_copper = _copper_layers(pf["pcb"]) or ["F.Cu", "B.Cu"]
    file_funcs: set[str] = set()
    for f in gerber_files:
        if f.suffix.lower() != ".gbr":
            continue
        head_text = f.read_text(encoding="utf-8", errors="replace")[:4096]
        for m in re.finditer(r"%TF\.FileFunction,([^*]+)\*%", head_text):
            file_funcs.add(m.group(1))
    missing_layers: list[str] = []
    if not any(fn.startswith("Profile") for fn in file_funcs):
        missing_layers.append("Edge.Cuts (Profile)")
    if not any(fn.startswith("Soldermask,Top") for fn in file_funcs):
        missing_layers.append("F.Mask (Soldermask,Top)")
    if not any(fn.startswith("Soldermask,Bot") for fn in file_funcs):
        missing_layers.append("B.Mask (Soldermask,Bot)")
    copper_funcs = [fn for fn in file_funcs if fn.startswith("Copper,")]
    if len(copper_funcs) < len(expected_copper):
        missing_layers.append(f"copper layers (found {len(copper_funcs)}, expected {len(expected_copper)})")
    if "F.Cu" in expected_copper and not any(fn.startswith("Copper,") and ",Top" in fn for fn in copper_funcs):
        missing_layers.append("F.Cu")
    if "B.Cu" in expected_copper and not any(fn.startswith("Copper,") and ",Bot" in fn for fn in copper_funcs):
        missing_layers.append("B.Cu")
    if missing_layers:
        raise ValueError(f"JLCPCB gerber set missing required fabrication layer(s): {', '.join(missing_layers)}")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in gerber_files:
            arc = f.relative_to(gerber_dir).as_posix()
            info = zipfile.ZipInfo(arc, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, f.read_bytes())

    # 2. Read schematic netlist + board sync-meta (for board_only / board-level DNP/BOM/POS flags).
    nl = schematic.parse_netlist(raw_xml)
    sch_by_ref = {c["ref"]: c for c in nl.get("components", []) if c.get("ref")}
    board_by_ref: dict[str, dict] = {}
    temp = pcb_io.allocate_temp(run, "export-jlcpcb-meta")
    try:
        meta_path = temp / "sync-meta.json"
        res = get_backend().sync_meta(pf["pcb"], meta_path, timeout=min(float(timeout), 600.0))
        if res.returncode != 0 or not meta_path.is_file():
            raise ValueError(f"failed to read board sync metadata (rc={res.returncode}): {res.stderr.strip()[:200]}")
        board_meta = read_json(meta_path) or {}
        for fp in board_meta.get("footprints", []):
            board_by_ref[fp["ref"]] = fp
    finally:
        if os.path.lexists(temp):
            try:
                remove_tree(temp, run.path)
            except Exception:
                pass

    def _flags(ref: str) -> tuple[bool, bool, bool, bool, bool]:
        sc = sch_by_ref.get(ref) or {}
        bf = board_by_ref.get(ref) or {}
        return (
            bool(sc.get("dnp") or bf.get("dnp")),
            bool(sc.get("exclude_from_bom") or bf.get("exclude_from_bom")),
            bool(sc.get("exclude_from_pos_files") or bf.get("exclude_from_pos_files")),
            bool(sc.get("exclude_from_board")),
            bool(bf.get("board_only")),
        )

    # 3. Account for component exclusions across schematic + board metadata.
    excluded_dnp: list[str] = []
    excluded_bom: list[str] = []
    excluded_pos: list[str] = []
    excluded_from_board: list[str] = []
    excluded_board_only: list[str] = []
    all_refs = sorted(set(sch_by_ref) | set(board_by_ref), key=_natural_ref_key)
    for ref in all_refs:
        is_dnp, ex_bom, ex_pos, ex_board, b_only = _flags(ref)
        if is_dnp:
            excluded_dnp.append(ref)
        elif ex_board:
            excluded_from_board.append(ref)
        elif b_only:
            excluded_board_only.append(ref)
        else:
            if ex_bom:
                excluded_bom.append(ref)
            if ex_pos:
                excluded_pos.append(ref)

    # 4. Generate JLCPCB CPL CSV first (Designator,Mid X,Mid Y,Layer,Rotation) so actual SMT CPL membership
    #    drives BOM/CPL alignment diagnostics (missing_lcsc_smd_refs vs missing_lcsc_tht_refs) and --smd-only-bom.
    cpl_rows: list[list[str]] = []
    unverified_rotations: list[dict] = []
    unverified_positions: list[dict] = []
    position_offsets_applied: list[dict] = []
    verified_rot_count = 0
    applied_rules: dict[str, int] = {}
    with open(raw_pos, "r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            ref = (row.get("Ref") or "").strip()
            if not ref:
                continue
            is_dnp, _ex_bom, ex_pos, ex_board, b_only = _flags(ref)
            if is_dnp or ex_pos or ex_board or b_only:
                continue
            side_raw = (row.get("Side") or "").strip().lower()
            layer = "Bottom" if side_raw == "bottom" else "Top"
            pos_x = float(row["PosX"])
            pos_y = float(row["PosY"])
            raw_rot = float(row["Rot"])
            package = (row.get("Package") or "").strip()
            bf = board_by_ref.get(ref) or {}
            fpid = bf.get("fpid") or (sch_by_ref.get(ref) or {}).get("footprint") or package
            rule = _match_rotation(fpid, package, rotation_rules)
            out_x, out_y = pos_x, pos_y
            if rule is not None:
                if layer == "Bottom":
                    base_rot = (180.0 - raw_rot) if rule["bottom_mirror"] else raw_rot
                    out_rot = _norm_deg(base_rot + rule["bottom_offset_deg"])
                else:
                    out_rot = _norm_deg(raw_rot + rule["offset_deg"])
                applied_rules[rule["pattern"]] = applied_rules.get(rule["pattern"], 0) + 1
                if rule["offset_x_mm"] != 0.0 or rule["offset_y_mm"] != 0.0:
                    out_x, out_y, dx, dy = _apply_jlcpcb_xy_offset(
                        pos_x, pos_y, raw_rot, layer, rule["offset_x_mm"], rule["offset_y_mm"]
                    )
                    position_offsets_applied.append({
                        "ref": ref,
                        "fpid": fpid,
                        "layer": layer,
                        "pattern": rule["pattern"],
                        "source": rule["source"],
                        "raw_rotation": round(raw_rot, 2),
                        "local_offset_mm": [round(rule["offset_x_mm"], 4), round(rule["offset_y_mm"], 4)],
                        "board_delta_mm": [round(dx, 4), round(dy, 4)],
                        "raw_pos_mm": [round(pos_x, 4), round(pos_y, 4)],
                        "output_pos_mm": [round(out_x, 4), round(out_y, 4)],
                    })
                if layer == "Bottom" and rule["source"] == "builtin" and not rule["explicit_bottom"]:
                    unverified_rotations.append({
                        "ref": ref, "fpid": fpid, "layer": layer,
                        "raw_rotation": round(raw_rot, 2), "output_rotation": out_rot,
                        "reason": "bottom_layer_builtin_rule",
                    })
                else:
                    verified_rot_count += 1
            else:
                out_rot = _norm_deg((180.0 - raw_rot) if layer == "Bottom" else raw_rot)
                unverified_rotations.append({
                    "ref": ref, "fpid": fpid, "layer": layer,
                    "raw_rotation": round(raw_rot, 2), "output_rotation": out_rot,
                    "reason": "no_matching_rule",
                })
            # Auto-detect asymmetric footprint origins (> 0.5 mm from pad bbox center) or empty copper pad
            # envelopes without an explicit XY offset rule.
            origin_offset_mm = float(bf.get("origin_offset_mm") or 0.0)
            pad_center = bf.get("pad_bbox_center")
            has_explicit_xy = bool(rule is not None and rule["explicit_xy"])
            if bf and pad_center is None and not has_explicit_xy:
                unverified_positions.append({
                    "ref": ref,
                    "fpid": fpid,
                    "layer": layer,
                    "origin_offset_mm": None,
                    "threshold_mm": ASYMMETRIC_ORIGIN_THRESHOLD_MM,
                    "pos_mm": bf.get("pos"),
                    "pad_bbox_center_mm": None,
                    "reason": "empty_copper_pad_envelope",
                })
            elif origin_offset_mm > ASYMMETRIC_ORIGIN_THRESHOLD_MM and not has_explicit_xy:
                fp_pos = bf.get("pos")
                pos_warn = {
                    "ref": ref,
                    "fpid": fpid,
                    "layer": layer,
                    "origin_offset_mm": round(origin_offset_mm, 4),
                    "threshold_mm": ASYMMETRIC_ORIGIN_THRESHOLD_MM,
                    "pos_mm": fp_pos,
                    "pad_bbox_center_mm": pad_center,
                    "reason": "asymmetric_origin_no_xy_rule",
                }
                if isinstance(fp_pos, list) and len(fp_pos) == 2 and isinstance(pad_center, list) and len(pad_center) == 2:
                    pos_warn["suggested_local_offset_mm"] = _suggest_jlcpcb_local_offset(
                        fp_pos, pad_center, raw_rot, layer
                    )
                unverified_positions.append(pos_warn)
            out_x = round(out_x, 4) + 0.0
            out_y = round(out_y, 4) + 0.0
            cpl_rows.append([ref, f"{out_x:.4f}mm", f"{out_y:.4f}mm", layer, f"{out_rot:g}"])

    cpl_rows.sort(key=lambda r: _natural_ref_key(r[0]))
    position_offsets_applied.sort(key=lambda r: _natural_ref_key(r["ref"]))
    unverified_rotations.sort(key=lambda r: _natural_ref_key(r["ref"]))
    unverified_positions.sort(key=lambda r: _natural_ref_key(r["ref"]))
    cpl_ref_set = {row[0] for row in cpl_rows}

    with open(cpl_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        writer.writerows(cpl_rows)

    # 5. Generate JLCPCB BOM CSV (Comment,Designator,Footprint,LCSC Part #) with CPL-aligned LCSC split.
    excluded_non_smd_bom: list[str] = []
    missing_lcsc_refs: list[str] = []
    missing_lcsc_smd_refs: list[str] = []
    missing_lcsc_tht_refs: list[str] = []
    bom_ref_set: set[str] = set()
    bom_groups: dict[tuple[str, str, str], list[str]] = {}
    for ref in sorted(sch_by_ref, key=_natural_ref_key):
        comp = sch_by_ref[ref]
        is_dnp, ex_bom, _ex_pos, ex_board, b_only = _flags(ref)
        if is_dnp or ex_board or b_only or ex_bom:
            continue
        if smd_only_bom and ref not in cpl_ref_set:
            excluded_non_smd_bom.append(ref)
            continue
        bom_ref_set.add(ref)
        fpid = comp.get("footprint") or (board_by_ref.get(ref) or {}).get("fpid") or ""
        fp_short = fpid.split(":", 1)[1] if ":" in fpid else fpid
        lcsc = _lookup_lcsc(comp)
        if not lcsc:
            missing_lcsc_refs.append(ref)
            if ref in cpl_ref_set:
                missing_lcsc_smd_refs.append(ref)
            else:
                missing_lcsc_tht_refs.append(ref)
        key = (comp.get("value") or "", fp_short, lcsc)
        bom_groups.setdefault(key, []).append(ref)

    bom_only_refs = sorted(bom_ref_set - cpl_ref_set, key=_natural_ref_key)
    cpl_only_refs = sorted(cpl_ref_set - bom_ref_set, key=_natural_ref_key)

    with open(bom_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        for (comment, fp_short, lcsc), refs in sorted(
            bom_groups.items(), key=lambda kv: _natural_ref_key(kv[1][0])
        ):
            writer.writerow([comment, ",".join(sorted(refs, key=_natural_ref_key)), fp_short, lcsc])

    # Remove intermediate staging files so outputs list only clean manufacturing deliverables.
    for staging in (raw_pos, raw_xml):
        if staging.is_file():
            remove_file(staging)

    extra_notes: list[str] = []
    if unverified_rotations:
        refs_preview = ", ".join(item["ref"] for item in unverified_rotations[:15])
        more = f" (+{len(unverified_rotations) - 15} more)" if len(unverified_rotations) > 15 else ""
        extra_notes.append(
            f"UNVERIFIED CPL ROTATIONS on {len(unverified_rotations)} part(s) ({refs_preview}{more}): "
            "verify in JLCPCB 3D placement viewer or supply an explicit --rotations override"
        )
    if unverified_positions:
        refs_preview = ", ".join(_pos_warn_label(item) for item in unverified_positions[:15])
        more = f" (+{len(unverified_positions) - 15} more)" if len(unverified_positions) > 15 else ""
        extra_notes.append(
            f"UNVERIFIED ASYMMETRIC CPL POSITIONS on {len(unverified_positions)} part(s) ({refs_preview}{more}): "
            f"|pad_bbox_center - pos| > {ASYMMETRIC_ORIGIN_THRESHOLD_MM} mm (or empty copper envelope) with no "
            "explicit offset_x_mm/offset_y_mm rule; verify in JLCPCB 3D placement viewer and pin via --rotations or "
            "profile jlcpcb.rotations"
        )
    if missing_lcsc_smd_refs:
        more = f" (+{len(missing_lcsc_smd_refs) - 15} more)" if len(missing_lcsc_smd_refs) > 15 else ""
        extra_notes.append(
            f"SMT BOM parts (in CPL) without LCSC Part # field ({len(missing_lcsc_smd_refs)}): "
            f"{', '.join(missing_lcsc_smd_refs[:15])}{more}"
        )
    if missing_lcsc_tht_refs:
        more = f" (+{len(missing_lcsc_tht_refs) - 15} more)" if len(missing_lcsc_tht_refs) > 15 else ""
        extra_notes.append(
            f"Non-CPL/THT BOM parts without LCSC Part # field ({len(missing_lcsc_tht_refs)}): "
            f"{', '.join(missing_lcsc_tht_refs[:15])}{more}"
        )

    info = {
        "gerber_zip": zip_path.name,
        "bom": bom_path.name,
        "cpl": cpl_path.name,
        "origin_mode": origin["used"],
        "bom_mode": "smd_only" if smd_only_bom else "all",
        "bom_rows": len(bom_groups),
        "bom_parts": sum(len(v) for v in bom_groups.values()),
        "cpl_parts": len(cpl_rows),
        "bom_only_refs": bom_only_refs,
        "cpl_only_refs": cpl_only_refs,
        "excluded_dnp": excluded_dnp,
        "excluded_from_bom": excluded_bom,
        "excluded_from_pos_files": excluded_pos,
        "excluded_from_board": excluded_from_board,
        "excluded_board_only": excluded_board_only,
        "excluded_non_smd_bom": excluded_non_smd_bom,
        "missing_lcsc_refs": missing_lcsc_refs,
        "missing_lcsc_smd_refs": missing_lcsc_smd_refs,
        "missing_lcsc_tht_refs": missing_lcsc_tht_refs,
        "verified_rotation_count": verified_rot_count,
        "rotation_rules_applied": applied_rules,
        "position_offsets_applied": position_offsets_applied,
        "unverified_rotations": unverified_rotations,
        "unverified_positions": unverified_positions,
    }
    return info, extra_notes


def cmd_export(a) -> int:
    run = Run.resolve(a.run)
    label = f"{dt.datetime.now():%Y%m%d-%H%M%S}-{a.kind}" if a.label is None else a.label
    if not LABEL_RE.fullmatch(label) or WIN_DEVICE_RE.fullmatch(label):
        die(f"export label must match {LABEL_RE.pattern} and not be a Windows device name: {label!r}")
    out = run.path / "exports" / label
    if not inside_unlinked(out, run.path):
        die(f"{out}: exports/ must be a plain folder inside the run (no link or junction)")
    if os.path.lexists(out):
        die(f"export {label} exists ({out}); kai never overwrites an export: choose another --label")
    rotations_arg = getattr(a, "rotations", None)
    smd_only_bom = bool(getattr(a, "smd_only_bom", False))
    if rotations_arg is not None and a.kind != "jlcpcb":
        die("--rotations is supported only with `kai export <run> jlcpcb`")
    if smd_only_bom and a.kind != "jlcpcb":
        die("--smd-only-bom is supported only with `kai export <run> jlcpcb`")
    pf = run.project_files("work")
    if a.kind == "jlcpcb":
        for need in (pf["pcb"], pf["sch"]):
            if not need.is_file():
                die(f"jlcpcb needs {need}, which does not exist")
        rotation_rules = _load_jlcpcb_rotations(run, rotations_arg)
    else:
        need = pf["sch"] if a.kind in ("bom", "sch-pdf") else pf["pcb"]
        if not need.is_file():
            die(f"{a.kind} needs {need}, which does not exist")
        rotation_rules = []
    steps, notes, origin = recipe(run, a.kind, out)
    try:
        for args in steps:
            plan(run, args, export_dir=out)  # every step is checked before anything is written
    except Refused as exc:
        die(f"refused (nothing was written): {exc}")
    sources = work_files(run)
    status = release_status(run, sources)
    out.mkdir(parents=True)
    if a.kind == "jlcpcb":
        (out / "gerbers").mkdir(parents=True)
    rc_v, so_v, _se, _ = run_cmd([KICAD_CLI, "version"], timeout=60)
    commands, errors = [], []
    jlcpcb_info = None
    try:
        for args in steps:
            try:
                rec = execute(run, args, timeout=a.timeout, export_dir=out)
            except Refused as exc:
                errors.append(f"refused: {exc}")
                break
            except Exception as exc:
                errors.append(f"step failed ({type(exc).__name__}): {exc}")
                break
            cmd = {"command_line": subprocess.list2cmdline(rec["command"]), "args": rec["command"], "rc": rec["rc"],
                   "elapsed": rec["elapsed"]}
            if rec["rc"]:
                cmd["stderr_tail"] = (rec["stderr"] or rec["stdout"]).strip()[-2000:]
            commands.append(cmd)
            if rec.get("project_files_changed"):
                errors.append(f"kicad-cli changed project files: {', '.join(rec['project_files_changed'][:10])}")
            if rec["rc"]:
                errors.append(f"kicad-cli exited {rec['rc']}")
                break
        if a.kind == "jlcpcb" and not errors:
            try:
                jlcpcb_info, extra_notes = _build_jlcpcb_bundle(
                    run, out, origin, rotation_rules, a.timeout, smd_only_bom=smd_only_bom
                )
                notes = [*notes, *extra_notes]
                if jlcpcb_info["unverified_rotations"]:
                    print(
                        f"kai: WARNING: JLCPCB CPL has {len(jlcpcb_info['unverified_rotations'])} part(s) with "
                        "unverified rotation(s); inspect in JLCPCB 3D viewer or pass --rotations",
                        file=sys.stderr,
                    )
                if jlcpcb_info["unverified_positions"]:
                    print(
                        f"kai: WARNING: JLCPCB CPL has {len(jlcpcb_info['unverified_positions'])} part(s) with "
                        f"asymmetric footprint origin (> {ASYMMETRIC_ORIGIN_THRESHOLD_MM} mm) or empty copper "
                        "envelope and no explicit XY offset rule; inspect in JLCPCB 3D viewer or pass --rotations "
                        "with offset_x_mm/offset_y_mm",
                        file=sys.stderr,
                    )
            except Exception as exc:
                errors.append(f"jlcpcb packaging failed: {exc}")
    finally:
        if a.kind == "jlcpcb":
            for staging in (out / "_raw-pos.csv", out / "_raw-netlist.xml"):
                if staging.is_file():
                    with contextlib.suppress(OSError):
                        remove_file(staging)
    files = sorted(({"path": f.relative_to(out).as_posix(), "sha256": sha256_file(f), "size": f.stat().st_size}
                    for f in _walk(out)), key=lambda o: o["path"])
    if not files:
        errors.append("no output files")
    if work_files(run) != sources:
        errors.append("work project files changed while exporting")
    if errors:  # an export that did not run cleanly is never a release
        status["release_status"] = UNVERIFIED
        status["release_reasons"].append(f"the export had errors: {'; '.join(errors)}")
    if jlcpcb_info is not None and jlcpcb_info["unverified_rotations"]:
        unv = jlcpcb_info["unverified_rotations"]
        refs_preview = ", ".join(item["ref"] for item in unv[:15])
        more = f" (+{len(unv) - 15} more)" if len(unv) > 15 else ""
        status["release_status"] = UNVERIFIED
        status["release_reasons"].append(
            f"JLCPCB CPL has {len(unv)} part(s) with unverified rotation(s) ({refs_preview}{more}): "
            "verify in JLCPCB 3D placement viewer and pin via --rotations or profile jlcpcb.rotations"
        )
    if jlcpcb_info is not None and jlcpcb_info["unverified_positions"]:
        unv_p = jlcpcb_info["unverified_positions"]
        refs_preview = ", ".join(_pos_warn_label(item) for item in unv_p[:15])
        more = f" (+{len(unv_p) - 15} more)" if len(unv_p) > 15 else ""
        status["release_status"] = UNVERIFIED
        status["release_reasons"].append(
            f"JLCPCB CPL has {len(unv_p)} part(s) with asymmetric footprint origin (> {ASYMMETRIC_ORIGIN_THRESHOLD_MM} mm) "
            f"or empty copper envelope and no explicit XY offset rule ({refs_preview}{more}): verify in JLCPCB 3D "
            "placement viewer and pin offset_x_mm/offset_y_mm via --rotations or profile jlcpcb.rotations"
        )
    manifest = {"kind": a.kind, "label": label, "created": now(), "run": run.path.name, "ok": not errors,
                "errors": errors, "commands": commands, "kicad_cli_version": so_v.strip() if rc_v == 0 else None,
                "outputs": files, "origin": origin, "work_files": sources, **status, "notes": notes}
    if jlcpcb_info is not None:
        manifest["jlcpcb"] = jlcpcb_info
    write_json(out / "manifest.json", manifest)
    run.journal("export", kind=a.kind, label=label, ok=not errors, files=len(files),
                release_status=status["release_status"])
    if status["release_status"] != VERIFIED:
        print(f"kai: *** {UNVERIFIED}: {'; '.join(status['release_reasons'])}. These files are not a "
              "verified release. ***", file=sys.stderr)
    out_summary = {"export": str(out), "ok": not errors, "errors": errors, "files": len(files),
                   "release_status": status["release_status"], "release_reasons": status["release_reasons"],
                   "release_notes": status["release_notes"]}
    if jlcpcb_info is not None:
        out_summary["jlcpcb"] = {
            k: jlcpcb_info[k] for k in ("gerber_zip", "bom", "cpl", "bom_mode", "bom_parts", "cpl_parts", "origin_mode")
        }
        out_summary["jlcpcb"]["unverified_rotation_count"] = len(jlcpcb_info["unverified_rotations"])
        out_summary["jlcpcb"]["unverified_position_count"] = len(jlcpcb_info["unverified_positions"])
        out_summary["jlcpcb"]["position_offset_count"] = len(jlcpcb_info["position_offsets_applied"])
        out_summary["jlcpcb"]["missing_lcsc_smd_count"] = len(jlcpcb_info["missing_lcsc_smd_refs"])
        out_summary["jlcpcb"]["missing_lcsc_tht_count"] = len(jlcpcb_info["missing_lcsc_tht_refs"])
    print_json(out_summary)
    return 0 if not errors else next((c["rc"] for c in commands if c["rc"]), 1)
