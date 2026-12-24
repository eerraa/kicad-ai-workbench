"""Schematic commands: ERC, netlist, context, pins, datasheets, kicad-happy, diff, review-merge."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from .core import (
    DS_CACHE, EXE, HAPPY, HAPPY_SCRIPTS, KICAD_CLI, SEED_DS_SOURCES, UNROUTED_PATTERN, VENV_PY, VENV_SCRIPTS,
    WORKBENCH, copy_file, die, fresh_output, inside_unlinked, is_link, now, print_json, read_json, remove_file,
    remove_tree, replace_file, run_cmd, sha256_file, write_bytes, write_json, write_text,
)
from .run import Run, _copy_tree
from .profiles import run_profile
from .project import cached, store_checked
from .check_inputs import erc_key, key as check_key, run_manifest


# --------------------------------------------------------------------------
# ERC
# --------------------------------------------------------------------------

def summarize_violation_report(raw: dict, kind: str) -> dict:
    """Compact, model-friendly summary of a kicad-cli ERC/DRC JSON report."""
    by_sev, by_type, excluded, items = {}, {}, {}, []
    sheets = raw.get("sheets") or [{"path": "", "violations": raw.get("violations", [])}]
    for sheet in sheets:
        for v in sheet.get("violations", []):
            sev = v.get("severity", "?")
            typ = v.get("type", "?")
            if v.get("excluded"):
                excluded[typ] = excluded.get(typ, 0) + 1
                continue
            by_sev[sev] = by_sev.get(sev, 0) + 1
            by_type[f"{sev}:{typ}"] = by_type.get(f"{sev}:{typ}", 0) + 1
            items.append({
                "sheet": sheet.get("path", ""), "severity": sev, "type": typ,
                "description": v.get("description", ""),
                "items": [i.get("description", "") for i in v.get("items", [])][:4],
            })
    out = {
        "kind": kind, "kicad_version": raw.get("kicad_version"),
        "by_severity": by_sev, "by_type": dict(sorted(by_type.items())),
        "excluded_by_type": excluded,
        "ignored_checks": [c.get("key") for c in raw.get("ignored_checks", [])],
        "violations": items,
    }
    if kind == "drc":
        unconnected = raw.get("unconnected_items", [])
        per_net: dict = {}
        for u in unconnected:
            for it in u.get("items", []):
                m = UNROUTED_PATTERN.search(it.get("description", ""))
                if m:
                    per_net[m.group(1)] = per_net.get(m.group(1), 0) + 1
                    break
        out["unconnected_count"] = len(unconnected)
        out["unconnected_by_net"] = dict(sorted(per_net.items(), key=lambda kv: -kv[1]))
        parity = raw.get("schematic_parity", [])
        out["parity_count"] = len(parity)
        out["parity"] = [{"type": p.get("type"), "description": p.get("description"),
                          "items": [i.get("description", "") for i in p.get("items", [])][:3]}
                         for p in parity]
    return out


def erc_settings_fingerprint(pro: Path) -> dict:
    data = read_json(pro, {})
    erc = data.get("erc", {})
    blob = json.dumps(erc, sort_keys=True).encode()
    ignored = sorted(k for k, v in erc.get("rule_severities", {}).items() if v == "ignore")
    return {"sha256": hashlib.sha256(blob).hexdigest(), "rules_set_to_ignore": ignored,
            "erc_exclusions_in_project": len(erc.get("erc_exclusions", []))}


# KiCad 10 ignores these when the project does not set them (ignored_checks of a project without ERC settings).
ERC_IGNORED_BY_DEFAULT = ("footprint_filter", "four_way_junction", "simulation_model_issue", "single_global_label")


def _strict_copy(run: Run, target: str) -> dict:
    """Scratch copy whose ERC rules set to 'ignore' are raised to 'warning'.

    Diagnostic only: the project's own settings are never changed, but a check the
    author switched off (e.g. single_global_label) can hide AI-generated label typos.
    """
    scratch = run.path / "scratch" / f"strict-{target}"
    try:  # a link or junction at scratch/ or strict-*/ would make the delete and copy below act outside the run
        if not inside_unlinked(scratch, run.path):
            raise ValueError(f"{scratch} leads through a symlink or junction")
        if os.path.lexists(scratch):
            remove_tree(scratch, run.path)
    except ValueError as exc:
        die(f"strict ERC copy refused: {exc}; remove it by hand")
    scratch.mkdir(parents=True)
    for rel in run.meta["copied_dirs"]:  # ERC never reads datasheets
        _copy_tree(run.tree(target) / rel, scratch / rel, extra_exclude=frozenset({"datasheets"}))
    _make_writable(scratch)
    base = scratch / run.meta["project_rel_dir"]
    pro = base / f"{run.meta['project_name']}.kicad_pro"
    data = read_json(pro, {})
    if not isinstance(data, dict):  # a null or non-object section reads as empty, at every level
        data = {}
    if not isinstance(data.get("erc"), dict):
        data["erc"] = {}
    if not isinstance(data["erc"].get("rule_severities"), dict):
        data["erc"]["rule_severities"] = {}
    sev = data["erc"]["rule_severities"]
    for k in ERC_IGNORED_BY_DEFAULT:
        sev.setdefault(k, "ignore")
    raised = sorted(k for k, v in sev.items() if v == "ignore")
    for k in raised:
        sev[k] = "warning"
    write_json(pro, data)
    return {"sch": base / f"{run.meta['project_name']}.kicad_sch", "raised": raised}


def _make_writable(tree: Path) -> None:
    """Clear read-only on the fresh copies in `tree`; a link or shared file there is refused, never changed."""
    for root, dirs, files in os.walk(tree):
        for name in dirs + files:  # checked before os.walk descends into dirs
            p = Path(root) / name
            if is_link(p) or (name in files and os.lstat(p).st_nlink > 1):
                die(f"strict ERC copy refused: {p} is a link or hard-linked file; remove it by hand")
        for name in files:
            p = Path(root) / name
            p.chmod(os.lstat(p).st_mode | stat.S_IWRITE)


def run_erc(run: Run, target: str = "work", force: bool = False, strict: bool = False) -> dict:
    pf = run.project_files(target)
    name = f"erc-{target}" + ("-strict" if strict else "")
    inputs = run_manifest(run, "erc", target)
    key = erc_key(inputs, name)
    if not force and (hit := cached(run, name, key)):
        hit["cached"] = True
        return hit
    try:
        read_json(pf["pro"], {})
    except (OSError, ValueError, RecursionError) as exc:  # its severities and exclusions would be unknown
        die(f"{pf['pro']} is not readable JSON ({exc}); "
            + ("repair it, or save the project in KiCad, before ERC" if target == "work" else
               "original/ must stay as it is: repair the source project and start a new run"))
    sch, raised = pf["sch"], []
    if strict:
        sc = _strict_copy(run, target)
        sch, raised = sc["sch"], sc["raised"]
    raw_path = fresh_output(run.reports / f"{name}.raw.json", run.path)  # kicad-cli writes a new file
    rc, out, err, secs = run_cmd(
        [KICAD_CLI, "sch", "erc", "--format", "json", "--severity-all", "--severity-exclusions",
         "--units", "mm", "--output", raw_path, sch],
        timeout=1800, log=run.path / "logs" / f"{name}.log")
    if rc != 0 or not raw_path.exists():
        die(f"kicad-cli ERC failed (rc={rc}): {err.strip()[:400]}")
    summary = summarize_violation_report(read_json(raw_path), "erc")
    summary["settings"] = erc_settings_fingerprint(pf["pro"])
    summary["strict_raised_rules"] = raised
    summary["seconds"] = round(secs, 1)
    store_checked(run, name, key, summary, inputs, target)
    run.journal("erc", target=target, strict=strict, by_severity=summary["by_severity"])
    return summary


def cmd_erc(a) -> int:
    run = Run.resolve(a.run)
    s = run_erc(run, a.target, a.force, a.strict)
    brief = {k: s[k] for k in ("by_severity", "by_type", "excluded_by_type", "ignored_checks", "settings",
                                "strict_raised_rules")}
    shown = s["violations"]
    if a.strict:
        # Show what the author's ignore settings were hiding first.
        shown = sorted(shown, key=lambda v: v["type"] not in s["strict_raised_rules"])
    brief["violations_shown"] = shown[: a.limit]
    brief["report"] = str(run.reports / (f"erc-{a.target}" + ("-strict" if a.strict else "") + ".json"))
    print_json(brief)
    return 0


# --------------------------------------------------------------------------
# Netlist
# --------------------------------------------------------------------------

POWER_NAME = re.compile(r"(^|/)(\+?\d+V\d*|V(CC|DD|BUS|BAT|SYS|IN|OUT|REG)\w*|SYS\w*|BAT\w*|GND\w*|PMID|REGN)",
                        re.IGNORECASE)
MPN_FIELD_KEYS = (
    "mpn", "manufacturer_part_number", "manufacturer part number", "manufacturer part #", "manufacturer part no",
    "mfr_part_number", "mfr part number", "mfr_pn", "mfr pn", "mfr part #",
    "mfg_part_number", "mfg part number", "mfg_pn", "mfg pn", "mfg part #",
)
LCSC_FIELD_KEYS = ("lcsc", "lcsc part #", "lcsc_part", "lcsc part", "jlcpcb", "jlcpcb part #")
LCSC_VENDOR_KEYS = (
    "vendor part number", "vendor_part_number", "vendor part #", "vendor_part", "vendor part", "vendor_pn",
    "vendor pn", "vendor", "supplier part number", "supplier_part_number", "supplier part #",
    "supplier_pn", "supplier pn", "supplier",
)
_VENDOR_LCSC_RE = re.compile(r"^LCSC\s+(C\d+)$", re.IGNORECASE)


def _lowered_bag(bag: dict | None) -> dict[str, str]:
    if not isinstance(bag, dict):
        return {}
    return {k.strip().lower(): v.strip() for k, v in bag.items()
            if isinstance(k, str) and isinstance(v, str) and v.strip()}


def lookup_mpn(fields: dict | None, properties: dict | None = None) -> str:
    """Return the first non-empty MPN from explicit MPN keys, preferring component fields over properties."""
    for lowered in (_lowered_bag(fields), _lowered_bag(properties)):
        for key in MPN_FIELD_KEYS:
            if key in lowered:
                return lowered[key]
    return ""


def lookup_lcsc(fields: dict | None, properties: dict | None = None) -> str:
    """Return the first non-empty LCSC/JLCPCB part number, checking dedicated keys in both bags before vendor fields."""
    bags = (_lowered_bag(fields), _lowered_bag(properties))
    for lowered in bags:
        for key in LCSC_FIELD_KEYS:
            if key in lowered:
                return lowered[key]
    for lowered in bags:
        for key in LCSC_VENDOR_KEYS:
            if (val := lowered.get(key)) and (m := _VENDOR_LCSC_RE.match(val)):
                return m.group(1).upper()
    return ""


def lookup_manufacturer(fields: dict | None, properties: dict | None = None) -> str:
    """Return component Manufacturer, preferring fields over properties (case-insensitive)."""
    for bag in (fields or {}, properties or {}):
        if not isinstance(bag, dict):
            continue
        exact = bag.get("Manufacturer")
        if isinstance(exact, str) and exact.strip():
            return exact.strip()
        for k, v in bag.items():
            if isinstance(k, str) and k.strip().lower() == "manufacturer" and isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _join_kiid_path(sheet_tstamps: str, sym_uuid: str) -> str:
    """Combine KiCad XML sheetpath tstamps (e.g. '/sheet-id/') and symbol UUID into canonical KIID_PATH."""
    parts = [seg for seg in (sheet_tstamps or "").split("/") if seg]
    sym_parts = [seg for seg in (sym_uuid or "").split("/") if seg]
    if not sym_parts:
        return ""
    if sym_uuid.startswith("/") and len(sym_parts) > 1:
        parts = sym_parts
    else:
        parts.extend(sym_parts)
    return "/" + "/".join(parts)


def parse_netlist(xml_path: Path) -> dict:
    root = ET.parse(xml_path).getroot()
    sheets = []
    for sh in root.findall("./design/sheet"):
        sheets.append({
            "number": sh.get("number") or "",
            "name": sh.get("name") or "",
            "tstamps": sh.get("tstamps") or "",
            "source": (sh.findtext("./title_block/source") or ""),
        })
    comp_elems = root.findall("./components/comp") or list(root.iter("comp"))
    comps = []
    for c in comp_elems:
        # Read direct ./fields/field only so KiCad 10 <variants> override fields never bleed into base fields.
        fields = {f.get("name"): (f.text or "") for f in c.findall("./fields/field") if f.get("name")}
        raw_props = [(p.get("name"), p.get("value")) for p in c.findall("property") if p.get("name")]
        prop_names = {k for k, _ in raw_props}
        props = {k: (v or "") for k, v in raw_props}
        lib = c.find("libsource")
        sp = c.find("sheetpath")
        sheetpath = {
            "names": (sp.get("names") or "") if sp is not None else "",
            "tstamps": (sp.get("tstamps") or "") if sp is not None else "",
        }
        raw_tstamps = (c.findtext("tstamps") or c.findtext("tstamp") or "").strip()
        tstamps = [tok for tok in raw_tstamps.split() if tok]
        kiid_paths = [_join_kiid_path(sheetpath["tstamps"], u) for u in tstamps]
        # KiCad's schematic-to-PCB updater selects GetKIIDs().front() (first tstamp) as primary footprint path.
        kiid_path = kiid_paths[0] if kiid_paths else ""
        comp_classes = sorted({
            (el.text or "").strip()
            for el in c.findall("./component_classes/class")
            if (el.text or "").strip()
        })
        description = (c.findtext("description") or fields.get("Description")
                       or props.get("Description") or (lib.get("description") if lib is not None else "") or "")
        comps.append({
            "ref": c.get("ref"), "value": (c.findtext("value") or ""),
            "footprint": (c.findtext("footprint") or ""), "datasheet": (c.findtext("datasheet") or ""),
            "description": description,
            "lib": f'{lib.get("lib")}:{lib.get("part")}' if lib is not None else "",
            "mpn": lookup_mpn(fields, props),
            "lcsc": lookup_lcsc(fields, props),
            "manufacturer": lookup_manufacturer(fields, props),
            "dnp": "dnp" in prop_names,
            "exclude_from_bom": "exclude_from_bom" in prop_names,
            "exclude_from_board": "exclude_from_board" in prop_names,
            "exclude_from_pos_files": "exclude_from_pos_files" in prop_names or None,  # written only when set
            "sheetpath": sheetpath,
            "sheetname": sheetpath["names"],
            "sheetfile": props.get("Sheetfile") or "",
            "component_classes": comp_classes,
            "tstamps": tstamps,
            "kiid_path": kiid_path,
            "kiid_paths": kiid_paths,
            "fields": fields,
            "properties": props,
        })
    variants = sorted({
        (v.get("name") or v.findtext("name") or "").strip()
        for v in root.findall("./variants/variant")
        if (v.get("name") or v.findtext("name") or "").strip()
    })
    nets = []
    for n in root.iter("net"):
        nodes = [{"ref": nd.get("ref"), "pin": nd.get("pin"), "function": nd.get("pinfunction") or "",
                  "type": nd.get("pintype") or ""} for nd in n.findall("node")]
        nets.append({"code": n.get("code") or "", "name": n.get("name"), "class": n.get("class") or "", "nodes": nodes})
    return {"components": comps, "nets": nets, "sheets": sheets, "variants": variants}


def parse_sexpr_netlist(sexpr_path: Path) -> dict:
    """Parse KiCad's native `--format kicadsexpr` netlist, preserving canonical escaped PCB net names."""
    from .library import _children, parse_sexpr

    def _first_atom(form: list, head: str, default: str = "") -> str:
        for child in _children(form, head):
            if len(child) > 1 and isinstance(child[1], str):
                return child[1]
        return default

    root, _ = parse_sexpr(sexpr_path.read_text(encoding="utf-8", errors="replace"))
    if not root or root[0] != "export":
        raise ValueError(f"not a KiCad S-expression netlist: {sexpr_path}")

    sheets = []
    for design in _children(root, "design"):
        for sh in _children(design, "sheet"):
            tb = _children(sh, "title_block")
            source = _first_atom(tb[0], "source") if tb else ""
            sheets.append({
                "number": _first_atom(sh, "number"),
                "name": _first_atom(sh, "name"),
                "tstamps": _first_atom(sh, "tstamps"),
                "source": source,
            })

    comps = []
    for comps_block in _children(root, "components"):
        for c in _children(comps_block, "comp"):
            fields: dict[str, str] = {}
            for fields_block in _children(c, "fields"):
                for f in _children(fields_block, "field"):
                    fname = _first_atom(f, "name")
                    if not fname:
                        continue
                    # KiCad sexpr: (field (name "Footprint") "R_0603") or (field (name "Datasheet"))
                    fval = next((tok for tok in f[1:] if isinstance(tok, str)), "")
                    fields[fname] = fval
            props: dict[str, str] = {}
            prop_names: set[str] = set()
            for p in _children(c, "property"):
                pname = _first_atom(p, "name")
                if pname:
                    prop_names.add(pname)
                    props[pname] = _first_atom(p, "value")
            libs = _children(c, "libsource")
            lib_form = libs[0] if libs else []
            lib_name = _first_atom(lib_form, "lib")
            lib_part = _first_atom(lib_form, "part")
            lib_desc = _first_atom(lib_form, "description")
            sps = _children(c, "sheetpath")
            sp_form = sps[0] if sps else []
            sheetpath = {
                "names": _first_atom(sp_form, "names"),
                "tstamps": _first_atom(sp_form, "tstamps"),
            }
            tstamps: list[str] = []
            for ts_form in _children(c, "tstamps"):
                for tok in ts_form[1:]:
                    if isinstance(tok, str) and tok.strip():
                        tstamps.extend(t for t in tok.split() if t)
            kiid_paths = [_join_kiid_path(sheetpath["tstamps"], u) for u in tstamps]
            kiid_path = kiid_paths[0] if kiid_paths else ""
            comp_classes: set[str] = set()
            for cc_block in _children(c, "component_classes"):
                for cls_form in _children(cc_block, "class"):
                    if len(cls_form) > 1 and isinstance(cls_form[1], str) and cls_form[1].strip():
                        comp_classes.add(cls_form[1].strip())
            unit_pins: set[str] = set()
            for units_block in _children(c, "units"):
                for unit_form in _children(units_block, "unit"):
                    for pins_block in _children(unit_form, "pins"):
                        for pin_form in _children(pins_block, "pin"):
                            pnum = _first_atom(pin_form, "num")
                            if pnum:
                                unit_pins.add(pnum)
            description = (_first_atom(c, "description") or fields.get("Description")
                           or props.get("Description") or lib_desc or "")
            comps.append({
                "ref": _first_atom(c, "ref"),
                "value": _first_atom(c, "value"),
                "footprint": _first_atom(c, "footprint"),
                "datasheet": _first_atom(c, "datasheet") or fields.get("Datasheet", ""),
                "description": description,
                "lib": f"{lib_name}:{lib_part}" if lib_name or lib_part else "",
                "mpn": lookup_mpn(fields, props),
                "lcsc": lookup_lcsc(fields, props),
                "manufacturer": lookup_manufacturer(fields, props),
                "dnp": "dnp" in prop_names,
                "exclude_from_bom": "exclude_from_bom" in prop_names,
                "exclude_from_board": "exclude_from_board" in prop_names,
                "exclude_from_pos_files": "exclude_from_pos_files" in prop_names or None,  # written only when set
                "sheetpath": sheetpath,
                "sheetname": sheetpath["names"],
                "sheetfile": props.get("Sheetfile") or "",
                "component_classes": sorted(comp_classes),
                "tstamps": tstamps,
                "kiid_path": kiid_path,
                "kiid_paths": kiid_paths,
                "fields": fields,
                "properties": props,
                "unit_pins": sorted(unit_pins),
            })

    variants: set[str] = set()
    for var_block in _children(root, "variants"):
        for v in _children(var_block, "variant"):
            vname = _first_atom(v, "name") or (v[1] if len(v) > 1 and isinstance(v[1], str) else "")
            if vname.strip():
                variants.add(vname.strip())

    nets = []
    for nets_block in _children(root, "nets"):
        for n in _children(nets_block, "net"):
            nodes = []
            for nd in _children(n, "node"):
                nodes.append({
                    "ref": _first_atom(nd, "ref"),
                    "pin": _first_atom(nd, "pin"),
                    "function": _first_atom(nd, "pinfunction"),
                    "type": _first_atom(nd, "pintype"),
                })
            nets.append({
                "code": _first_atom(n, "code"),
                "name": _first_atom(n, "name"),
                "class": _first_atom(n, "class"),
                "nodes": nodes,
            })

    return {"components": comps, "nets": nets, "sheets": sheets, "variants": sorted(variants)}


def analyze_netlist(nl: dict) -> dict:
    nets = nl["nets"]
    unconnected, single, multi_power_out, undriven, power = {}, [], [], [], []
    for n in nets:
        types = [nd["type"] for nd in n["nodes"]]
        if n["name"].startswith("unconnected-"):
            for nd in n["nodes"]:
                unconnected.setdefault(nd["ref"], []).append(
                    f'{nd["pin"]}:{nd["function"] or "?"}({nd["type"]})')
            continue
        if len(n["nodes"]) == 1:
            nd = n["nodes"][0]
            single.append(f'{n["name"]} -> {nd["ref"]}.{nd["pin"]}:{nd["function"]}({nd["type"]})')
        pouts = [f'{nd["ref"]}.{nd["pin"]}' for nd in n["nodes"] if nd["type"].startswith("power_out")]
        if len(pouts) > 1:
            multi_power_out.append({"net": n["name"], "power_out_pins": pouts})
        drivers = {"output", "bidirectional", "tri_state", "passive", "power_out", "open_collector",
                   "open_emitter", "free", "unspecified"}
        if types and not any(t.split("+")[0] in drivers for t in types):
            undriven.append(f'{n["name"]} ({", ".join(sorted(set(types)))})')
        if POWER_NAME.search(n["name"]) or any(t.startswith("power_in") for t in types):
            power.append(n["name"])
    comps = nl["components"]
    return {
        "component_count": len(comps), "net_count": len(nets),
        "dnp": sorted(c["ref"] for c in comps if c["dnp"]),
        "missing_footprint": sorted(c["ref"] for c in comps if not c["footprint"] and not c["exclude_from_board"]),
        "missing_mpn": sorted(c["ref"] for c in comps if not c["mpn"] and not c["dnp"]),
        "unconnected_pins_by_ref": dict(sorted(unconnected.items())),
        "single_node_nets": single,
        "multiple_power_out": multi_power_out,
        "input_only_nets": undriven,
        "power_nets": sorted(power),
    }


def run_netlist(run: Run, target: str = "work", force: bool = False) -> dict:
    pf = run.project_files(target)
    inputs = run_manifest(run, "netlist", target)
    key = check_key(inputs, f"netlist:v4:{target}")
    parsed_path = run.reports / f"netlist-{target}.parsed.json"
    if not force and parsed_path.exists() and (hit := cached(run, f"netlist-{target}", key)):
        hit["cached"] = True
        return hit
    xml_path = fresh_output(run.reports / f"netlist-{target}.xml", run.path)  # kicad-cli writes a new file
    rc, out, err, _ = run_cmd(
        [KICAD_CLI, "sch", "export", "netlist", "--format", "kicadxml", "--output", xml_path, pf["sch"]],
        timeout=1800, log=run.path / "logs" / f"netlist-{target}.log")
    if rc != 0 or not xml_path.exists():
        die(f"netlist export failed (rc={rc}): {err.strip()[:400]}")
    nl = parse_netlist(xml_path)
    # Review plans bind the SHA-256 of this file, so it keeps stating an absent position exclusion as false.
    write_json(run.reports / f"netlist-{target}.parsed.json", {**nl, "components": [
        {**c, "exclude_from_pos_files": bool(c["exclude_from_pos_files"])} for c in nl["components"]]})
    summary = analyze_netlist(nl)
    store_checked(run, f"netlist-{target}", key, summary, inputs, target)
    run.journal("netlist", target=target, components=summary["component_count"], nets=summary["net_count"])
    return summary


def cmd_netlist(a) -> int:
    run = Run.resolve(a.run)
    s = run_netlist(run, a.target, a.force)
    s["parsed"] = str(run.reports / f"netlist-{a.target}.parsed.json")
    print_json(s)
    return 0


def cmd_context(a) -> int:
    """Compact review context: every listed part with pin->net, plus the nets touching them.

    This is what a reviewer (human or AI) reads instead of the raw netlist.
    """
    run = Run.resolve(a.run)
    run_netlist(run, a.target)
    nl = read_json(run.reports / f"netlist-{a.target}.parsed.json")
    # Default comes from the run's profile (e.g. keyboards hide matrix SW*/D*);
    # pass --skip-refs "" to show everything.
    skip_rx = a.skip_refs if a.skip_refs is not None else run_profile(run).get("context_skip_refs")
    skip = re.compile(skip_rx) if skip_rx else None
    pins: dict = {}
    for n in nl["nets"]:
        for nd in n["nodes"]:
            pins.setdefault(nd["ref"], []).append((nd["pin"], nd["function"], nd["type"], n["name"]))

    def pin_key(row):
        p = row[0]
        return (0, int(p), "") if p.isdigit() else (1, 0, p)
    lines = [f"# Review context — {run.meta['name']} ({a.target})", "",
             "Format: `pin function (type) -> net`. `unconnected-*` nets are no-connect pins.", ""]
    if skip:
        lines += [f"Not listed part by part: references matching `{skip_rx}` (profile `context_skip_refs`); "
                  "inspect any of them with `kai pins <run> REF`.", ""]
    shown_refs = set()
    for c in sorted(nl["components"], key=lambda c: (re.sub(r"\d+", "", c["ref"]), int(re.sub(r"\D", "", c["ref"]) or 0))):
        if skip and skip.match(c["ref"]):
            continue
        shown_refs.add(c["ref"])
        flags = " DNP" if c["dnp"] else ""
        lines.append(f"## {c['ref']} — {c['value']} — {c['mpn'] or 'no MPN'} — {c['footprint']}{flags}")
        for p, fn, t, net in sorted(pins.get(c["ref"], []), key=pin_key):
            lines.append(f"- {p} {fn} ({t}) -> {net}")
        lines.append("")
    lines += ["# Nets (excluding nets that only join skipped references)", ""]
    for n in sorted(nl["nets"], key=lambda n: n["name"]):
        nodes = [f'{nd["ref"]}.{nd["pin"]}' for nd in n["nodes"]]
        if n["name"].startswith("unconnected-") or not any(nd["ref"] in shown_refs for nd in n["nodes"]):
            continue
        hidden = sum(1 for nd in n["nodes"] if nd["ref"] not in shown_refs)
        vis = [x for x, nd in zip(nodes, n["nodes"]) if nd["ref"] in shown_refs]
        lines.append(f"- {n['name']} [{n['class'] or 'Default'}]: {', '.join(vis)}"
                     + (f" (+{hidden} skipped nodes)" if hidden else ""))
    out = run.reports / f"review-context-{a.target}.md"
    write_text(out, "\n".join(lines) + "\n")
    print(str(out))
    return 0


def cmd_pins(a) -> int:
    """Pin-to-net table for selected references (for datasheet comparison)."""
    run = Run.resolve(a.run)
    run_netlist(run, a.target)
    nl = read_json(run.reports / f"netlist-{a.target}.parsed.json")
    refs = set(a.refs.split(","))
    table: dict = {r: [] for r in refs}
    for n in nl["nets"]:
        for nd in n["nodes"]:
            if nd["ref"] in refs:
                table[nd["ref"]].append((nd["pin"], nd["function"], nd["type"], n["name"]))
    comp = {c["ref"]: c for c in nl["components"]}
    out = {}
    for r in sorted(refs):
        def pin_key(row):
            return (0, int(row[0])) if row[0].isdigit() else (1, row[0])
        out[r] = {"value": comp.get(r, {}).get("value"), "mpn": comp.get(r, {}).get("mpn"),
                  "footprint": comp.get(r, {}).get("footprint"),
                  "pins": [f"{p} {fn} ({t}) -> {net}" for p, fn, t, net in sorted(table[r], key=pin_key)]}
    print_json(out)
    return 0


# --------------------------------------------------------------------------
# datasheets: shared cache (workbench/datasheets) -> run copy for kicad-happy
# --------------------------------------------------------------------------

# DS_CACHE lives under core.DATA_ROOT / "datasheets" (imported from .core).
DATASHEET_USER_AGENT = "kicad-ai-workbench/0.1 (+https://github.com/kicad-ai-workbench)"
DATASHEET_MAX_BYTES = 50 * 1024 * 1024  # 50 MiB
DATASHEET_TIMEOUT_S = 60.0
DATASHEET_MAX_REDIRECTS = 5


def _is_disallowed_ip(addr: str) -> bool:
    import ipaddress
    ip = ipaddress.ip_address(addr)
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def _validate_public_https_url(url: str, *, resolver=None) -> str:
    """Validate that `url` is a public HTTPS URL without credentials or local/private DNS targets."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    if not isinstance(url, str) or not url.strip():
        raise ValueError("empty datasheet URL")
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https":
        raise ValueError(f"only https:// datasheet URLs are allowed (got {parts.scheme or 'no scheme'})")
    if parts.username or parts.password:
        raise ValueError("datasheet URL must not embed credentials")
    host = (parts.hostname or "").strip().rstrip(".")
    if not host:
        raise ValueError("datasheet URL missing host")
    low = host.lower()
    if low == "localhost" or low.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"refused non-public datasheet host: {host}")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if _is_disallowed_ip(host):
            raise ValueError(f"refused non-public datasheet IP: {host}")
        return url.strip()
    resolve_fn = socket.getaddrinfo if resolver is None else resolver
    try:
        infos = resolve_fn(host, parts.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"cannot resolve datasheet host {host}: {exc}") from None
    addrs = sorted({info[4][0] for info in infos if info and len(info) >= 5 and info[4]})
    if not addrs:
        raise ValueError(f"datasheet host {host} resolved to no addresses")
    for addr in addrs:
        if _is_disallowed_ip(addr):
            raise ValueError(f"refused non-public resolved IP {addr} for host {host}")
    return url.strip()


def _fetch_pdf(
    url: str,
    dest: Path,
    *,
    max_bytes: int = DATASHEET_MAX_BYTES,
    timeout: float = DATASHEET_TIMEOUT_S,
    max_redirects: int = DATASHEET_MAX_REDIRECTS,
    resolver=None,
) -> dict:
    import time as _time
    import urllib.request
    from urllib.parse import urljoin

    deadline = _time.monotonic() + float(timeout)
    try:
        safe_url = _validate_public_https_url(url, resolver=resolver)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)[:200]}
    if _time.monotonic() > deadline:
        return {"ok": False, "error": f"download exceeded timeout ({timeout:g}s)"}

    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def __init__(self):
            self.hops = 0

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self.hops += 1
            if self.hops > max_redirects:
                raise ValueError(f"too many redirects (>{max_redirects})")
            if _time.monotonic() > deadline:
                raise TimeoutError(f"download exceeded timeout ({timeout:g}s)")
            resolved = urljoin(req.full_url, newurl)
            _validate_public_https_url(resolved, resolver=resolver)
            return super().redirect_request(req, fp, code, msg, headers, resolved)

    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(safe_url, headers={
        "User-Agent": DATASHEET_USER_AGENT,
        "Accept": "application/pdf,*/*",
    })
    chunks: list[bytes] = []
    total = 0
    try:
        rem = deadline - _time.monotonic()
        if rem <= 0:
            return {"ok": False, "error": f"download exceeded timeout ({timeout:g}s)"}
        with opener.open(req, timeout=rem) as resp:
            final_url = getattr(resp, "geturl", lambda: safe_url)()
            if final_url and final_url != safe_url:
                _validate_public_https_url(final_url, resolver=resolver)
            read_fn = resp.read1 if callable(getattr(type(resp), "read1", None)) else resp.read
            while True:
                if _time.monotonic() > deadline:
                    return {"ok": False, "error": f"download exceeded timeout ({timeout:g}s)"}
                chunk = read_fn(65536)
                if _time.monotonic() > deadline:
                    return {"ok": False, "error": f"download exceeded timeout ({timeout:g}s)"}
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return {"ok": False, "error": f"response exceeded size limit ({max_bytes} bytes)"}
                chunks.append(chunk)
    except Exception as exc:  # network/HTTP/validation errors are reported, not fatal
        return {"ok": False, "error": str(exc)[:200]}
    data = b"".join(chunks)
    if not data.startswith(b"%PDF-"):
        return {"ok": False, "error": f"not a PDF ({len(data)} bytes)"}
    # A new file replaces the cached name: runs and archives hard-link the old file,
    # which keeps its content and read-only flag for them (never written in place).
    write_bytes(dest, data)
    return {"ok": True, "bytes": len(data)}


def _link_datasheet(src: Path, dst: Path) -> str:
    """Hard-link `dst` to the cache file `src` (copy when linking fails) and make it read-only.

    A hard link shares its content and read-only flag with the cache file, so the flag
    keeps an edit in the run from changing the shared cache. An older `dst` (a copy, or
    a link to an older or other cache file) is replaced as a name, so the file it named
    stays read-only for its other links. Returns "link" or "copy".
    """
    if os.path.lexists(dst) and os.path.samestat(os.lstat(dst), os.stat(src)):
        how = "link"
    else:
        part = dst.with_name(f".{dst.name}.{secrets.token_hex(8)}.part")  # os.link creates it new, or fails
        try:
            os.link(src, part)
        except OSError:  # e.g. another volume or a file system without hard links
            copy_file(src, dst, writable=False)  # a new file too: never written through a link at dst
            how = "copy"
        else:
            how = "link"
            try:
                replace_file(part, dst)
            except BaseException:
                remove_file(part)
                raise
    dst.chmod(os.lstat(dst).st_mode & ~stat.S_IWRITE)
    return how


def _pdf_pages(path: Path) -> int | None:
    rc, out, _, _ = run_cmd([VENV_PY, "-X", "utf8", "-m", "kai.pdfshim", "pdfinfo", path], timeout=120)
    m = re.search(r"Pages:\s+(\d+)", out)
    return int(m.group(1)) if m else None


def _managed_cache_pdf(cache_components: dict, key: str) -> Path | None:
    entry = cache_components.get(key)
    fname = entry.get("file") if isinstance(entry, dict) else None
    if not isinstance(fname, str) or not fname or Path(fname).name != fname:
        return None
    path = DS_CACHE / fname
    return path if path.is_file() else None


def _valid_run_datasheet_entry(proj_ds: Path, run_root: Path, entry) -> bool:
    if not isinstance(entry, dict):
        return False
    fname, expected_sha = entry.get("file"), entry.get("sha256")
    if not isinstance(fname, str) or not fname or Path(fname).name != fname or not isinstance(expected_sha, str) or not expected_sha:
        return False
    run_file = proj_ds / fname
    return inside_unlinked(run_file, run_root) and run_file.is_file() and sha256_file(run_file) == expected_sha


def cmd_datasheets(a) -> int:
    run = Run.resolve(a.run)
    run_netlist(run, "work")
    nl = read_json(run.reports / "netlist-work.parsed.json")
    seed_sources = read_json(SEED_DS_SOURCES, {})
    local_sources = read_json(DS_CACHE / "sources.json", {})
    sources: dict = {}
    if isinstance(seed_sources, dict):
        sources.update(seed_sources)
    if isinstance(local_sources, dict):
        sources.update(local_sources)
    cache_manifest = read_json(DS_CACHE / "manifest.json", {"components": {}})
    cache_components = cache_manifest.setdefault("components", {})
    wanted = {r.strip() for r in a.refs.split(",") if r.strip()} if a.refs else None
    all_refs_by_key: dict[str, list[str]] = {}
    target_by_key: dict[str, dict] = {}
    skipped_no_mpn: list[dict] = []
    no_source: list[str] = []
    for c in nl["components"]:
        if c.get("dnp"):
            continue
        ref = c["ref"]
        mpn = (c.get("mpn") or "").strip() or lookup_mpn(c.get("fields"), c.get("properties"))
        val = (c.get("value") or "").strip()
        ds_url = (c.get("datasheet") or "").strip()
        if mpn:
            key, from_mpn = mpn, True
        elif val and (val in sources or _managed_cache_pdf(cache_components, val) is not None):
            key, from_mpn = val, False
        else:
            if wanted is None or ref in wanted:
                if ds_url.startswith(("http://", "https://")):
                    skipped_no_mpn.append({"ref": ref, "value": val, "url": ds_url})
                else:
                    no_source.append(ref)
            continue
        all_refs_by_key.setdefault(key, []).append(ref)
        if wanted is None or ref in wanted:
            info = target_by_key.setdefault(key, {"refs": [], "urls": []})
            info["refs"].append(ref)
            if from_mpn and ds_url.startswith(("http://", "https://")) and ds_url not in info["urls"]:
                info["urls"].append(ds_url)
    results = {}
    cache_dirty = False
    for mpn, info in sorted(target_by_key.items()):
        cached_pdf = _managed_cache_pdf(cache_components, mpn)
        if cached_pdf is not None and not a.refresh:
            results[mpn] = {"status": "cached", "file": cached_pdf.name}
            continue
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", mpn)
        dest = DS_CACHE / f"{safe}.pdf"
        tried = []
        for url in [sources.get(mpn), *info["urls"]]:
            if not url or not url.startswith(("http://", "https://")) or url in tried:
                continue
            DS_CACHE.mkdir(parents=True, exist_ok=True)
            tried.append(url)
            res = _fetch_pdf(url, dest)
            if res["ok"]:
                entry = {"file": dest.name, "source": url, "sha256": sha256_file(dest), "bytes": res["bytes"],
                         "pages": _pdf_pages(dest), "fetched": now(),
                         "authority": "manufacturer" if url == sources.get(mpn) else "schematic Datasheet field"}
                cache_components[mpn] = entry
                cache_dirty = True
                results[mpn] = {"status": "downloaded", **entry}
                break
            results[mpn] = {"status": "failed", "tried": tried, "error": res["error"]}
    if cache_dirty:
        write_json(DS_CACHE / "manifest.json", cache_manifest)
    # kicad-happy looks for <project>/datasheets/manifest.json keyed by MPN.
    proj_ds = run.project_files("work")["dir"] / "datasheets"
    if not inside_unlinked(proj_ds, run.path):  # a junction here would put links and manifest outside the run
        die(f"{proj_ds} leads through a symlink or junction; remove it by hand")
    proj_ds.mkdir(parents=True, exist_ok=True)
    prior_raw = read_json(proj_ds / "manifest.json", {})
    prior_components = prior_raw.get("components") if isinstance(prior_raw, dict) else {}
    if not isinstance(prior_components, dict):
        prior_components = {}
    placed = {"link": 0, "copy": 0}
    placed_entries: dict[str, dict] = {}
    for key in target_by_key:
        src = _managed_cache_pdf(cache_components, key)
        if src is not None:
            placed[_link_datasheet(src, proj_ds / src.name)] += 1
            placed_entries[key] = cache_components[key]
    run_manifest = {"components": {}}
    for key, refs in all_refs_by_key.items():
        if key in placed_entries:
            run_manifest["components"][key] = {**placed_entries[key], "refs": refs}
        elif key in prior_components and _valid_run_datasheet_entry(proj_ds, run.path, prior_components[key]):
            run_manifest["components"][key] = {**prior_components[key], "refs": refs}
    write_json(proj_ds / "manifest.json", run_manifest)
    available = sum(1 for key in target_by_key if key in run_manifest["components"])
    missing = sorted(key for key in target_by_key if key not in run_manifest["components"])
    run.journal("datasheets", available=available, missing=missing)
    print_json({"available": available, "missing": missing, "skipped_no_mpn": skipped_no_mpn,
                "no_mpn_or_url": no_source,
                "results": {k: {kk: vv for kk, vv in v.items() if kk in ("status", "source", "pages", "error")}
                            for k, v in results.items()},
                "run_datasheets": str(proj_ds), "hard_linked": placed["link"], "copied": placed["copy"]})
    return 0


# --------------------------------------------------------------------------
# kicad-happy analyzers (stdlib-only Python, run on the run copy)
# --------------------------------------------------------------------------

HAPPY_FILES = {"schematic": "schematic.json", "pcb": "pcb.json", "cross": "cross_analysis.json"}


def happy_current(run, *, pcb=False):
    """Only use successful work analyses that still match both inputs and outputs."""
    from .export import work_files
    happy = read_json(run.reports / "happy-summary.json") or {}
    current = (read_json(run.path / "analysis/manifest.json") or {}).get("current")
    if not current or happy.get("analysis_run") != current or not happy.get("work_files"):
        return False
    work = work_files(run)
    keys = ("pro", "schematic_sheets", "outside_work") + (("pcb", "dru") if pcb else ())
    if any(happy["work_files"].get(key) != work[key] for key in keys):
        return False
    steps = happy.get("steps", {})
    if any(step.get("rc") != 0 for step in steps.values()):
        return False
    # the cross analysis is hashed since kai records it; an older summary has no hash to compare
    cross = ("cross",) if pcb and "sha256" in steps.get("cross", {}) else ()
    for name in (("schematic", "pcb", *cross) if pcb else ("schematic",)):
        path = run.path / "analysis" / current / HAPPY_FILES[name]
        if (name not in steps or not inside_unlinked(path, run.path / "analysis") or not path.is_file()
                or steps[name].get("sha256") != sha256_file(path)):
            return False
    return True


def cmd_happy(a) -> int:
    from .advisory import analyzer_digest
    from .export import work_files
    run = Run.resolve(a.run)
    inputs = work_files(run) if a.target == "work" else None
    analyzer = analyzer_digest()
    pf = run.project_files(a.target)
    adir = run.path / "analysis"
    logs = run.path / "logs"
    results = {}
    steps = [("schematic", [VENV_PY, HAPPY_SCRIPTS / "analyze_schematic.py", pf["sch"],
                            "--analysis-dir", adir, "--compact"])]
    if pf["pcb"].exists() and not a.no_pcb:
        steps.append(("pcb", [VENV_PY, HAPPY_SCRIPTS / "analyze_pcb.py", pf["pcb"],
                              "--analysis-dir", adir, "--full", "--compact"]))
    for name, cmd in steps:
        rc, out, err, secs = run_cmd(cmd, cwd=pf["dir"], timeout=1800, log=logs / f"happy-{name}.log")
        results[name] = {"rc": rc, "seconds": round(secs, 1)}
    manifest = read_json(adir / "manifest.json", {})
    current = manifest.get("current") or manifest.get("current_run")
    run_dir = adir / current if current else None
    if run_dir and not inside_unlinked(run_dir, adir):
        die("invalid analysis directory")
    for name in results:
        path = run_dir / f"{name}.json" if run_dir else None
        if path and inside_unlinked(path, adir) and path.is_file():
            results[name]["sha256"] = sha256_file(path)
    if run_dir and (run_dir / "schematic.json").exists() and (run_dir / "pcb.json").exists():
        rc, _, _, secs = run_cmd([VENV_PY, HAPPY_SCRIPTS / "cross_analysis.py",
                                  "--schematic", run_dir / "schematic.json", "--pcb", run_dir / "pcb.json",
                                  "--analysis-dir", adir],
                                 cwd=pf["dir"], timeout=900, log=logs / "happy-cross.log")
        results["cross"] = {"rc": rc, "seconds": round(secs, 1)}
        cross = run_dir / HAPPY_FILES["cross"]
        if inside_unlinked(cross, adir) and cross.is_file():
            results["cross"]["sha256"] = sha256_file(cross)
    rc, out, _, _ = run_cmd([VENV_PY, HAPPY_SCRIPTS / "summarize_findings.py", adir, "--json",
                             "--top", str(a.top)], cwd=pf["dir"], timeout=600, log=logs / "happy-summary.log")
    summary = {}
    if rc == 0:
        try:
            summary = json.loads(out)
        except json.JSONDecodeError:
            summary = {"raw": out[-4000:]}
    if inputs is not None and work_files(run) != inputs:
        print("[kai] WARNING: work files changed while the analyzers ran; their output is not kept as current "
              "evidence", file=sys.stderr)
        inputs = None
    write_json(run.reports / "happy-summary.json", {"steps": results, "analysis_run": current,
                                                    "analyzer_sha256": analyzer, "work_files": inputs,
                                                    "summary": summary})
    run.journal("happy", steps=results, analysis_run=current)
    print_json({"steps": results, "analysis_dir": str(adir), "analysis_run": current,
                "summary_file": str(run.reports / "happy-summary.json")})
    return 0 if all(r["rc"] == 0 for r in results.values()) else 1


def _is_anon_net(name: str) -> bool:
    return not name or name.startswith("Net-(") or "/Net-(" in name


def diff_netlists(old_nl: dict | None, new_nl: dict) -> dict:
    """Compare two parsed netlists by net correspondence (shared by `kai diff`, `edit --check`, and netlist_diff.py).
    `old` and `new` of a reconnected pin are a net name, `<NC>`, None without the pin, or the sorted names where pins
    that share the number are on several nets."""
    def comp_map(nl: dict | None) -> dict[str, dict]:
        out = {}
        for c in (nl or {}).get("components") or ():
            if (ref := c.get("ref")) is None:
                continue
            f, p = c.get("fields"), c.get("properties")
            out[ref] = {"value": c.get("value") or "", "footprint": c.get("footprint") or "",
                        "mpn": c.get("mpn") or lookup_mpn(f, p), "lcsc": c.get("lcsc") or lookup_lcsc(f, p),
                        "manufacturer": c.get("manufacturer") or lookup_manufacturer(f, p),
                        "dnp": bool(c.get("dnp"))}
        return out

    def extract_nets(nl: dict | None) -> tuple[dict[str, frozenset[str]], set[str]]:
        raw: dict[str, set[str]] = {}
        nc: set[str] = set()
        for n in (nl or {}).get("nets") or ():
            name = n.get("name") or ""
            pins = {f'{nd["ref"]}.{nd["pin"]}' for nd in n.get("nodes") or ()}
            if not pins:
                continue
            if name.startswith("unconnected-"):
                nc.update(pins)
            else:
                raw.setdefault(name, set()).update(pins)
        return {k: frozenset(v) for k, v in raw.items()}, nc

    old_c, new_c = comp_map(old_nl), comp_map(new_nl)
    old_nets, old_nc = extract_nets(old_nl)
    new_nets, new_nc = extract_nets(new_nl)

    # 1. Pair non-anonymous, non-NC nets 1:1 by identical name.
    old_id: dict[str, tuple] = {n: ("named", n) for n in set(old_nets) & set(new_nets) if not _is_anon_net(n)}
    new_id: dict[str, tuple] = dict(old_id)
    # 2. Pair remaining non-NC nets by unique exact pin membership (pure rename / stable anonymous net).
    rem_old: dict[frozenset[str], list[str]] = {}
    for n, pins in old_nets.items():
        if n not in old_id:
            rem_old.setdefault(pins, []).append(n)
    rem_new: dict[frozenset[str], list[str]] = {}
    for n, pins in new_nets.items():
        if n not in new_id:
            rem_new.setdefault(pins, []).append(n)
    for pins, o_names in rem_old.items():
        n_names = rem_new.get(pins)
        if len(o_names) == 1 and n_names and len(n_names) == 1:
            old_id[o_names[0]] = new_id[n_names[0]] = ("exact", o_names[0], n_names[0])

    def pin_map(nets, nc, ids, tag):
        """Pin -> {net correspondence: net name}, several where pins of the symbol share the number."""
        pm = {p: {("nc",): "<NC>"} for p in nc}
        for n, pins in nets.items():
            for p in pins:
                pm.setdefault(p, {})[ids.get(n, (tag, n))] = n
        return pm

    def names(found):
        return sorted(found.values()) if len(found) > 1 else next(iter(found.values()), None)

    old_p, new_p = pin_map(old_nets, old_nc, old_id, "old"), pin_map(new_nets, new_nc, new_id, "new")
    reconnected = {}
    for p in sorted(set(old_p) | set(new_p)):
        o, n = old_p.get(p, {}), new_p.get(p, {})
        if o.keys() != n.keys():
            reconnected[p] = {"old": names(o), "new": names(n)}
    return {
        "components_added": sorted(set(new_c) - set(old_c)),
        "components_removed": sorted(set(old_c) - set(new_c)),
        "components_changed": {r: [old_c[r], new_c[r]] for r in sorted(set(old_c) & set(new_c)) if old_c[r] != new_c[r]},
        "pins_reconnected": reconnected,
    }


def format_netlist_diff(out: dict) -> str:
    """Human-readable summary for a diff_netlists() payload."""
    lines = [f"components added={len(out['components_added'])} removed={len(out['components_removed'])} "
             f"changed={len(out['components_changed'])} pins_reconnected={len(out['pins_reconnected'])}"]
    for k in ("components_added", "components_removed"):
        if out[k]:
            lines.append(f"{k}: {', '.join(out[k])}")
    for r, (o, n) in out["components_changed"].items():
        lines.append(f"changed {r}: {o} -> {n}")
    by_edge: dict[tuple, list[str]] = {}
    for p, v in out["pins_reconnected"].items():
        edge = tuple(", ".join(v[k]) if isinstance(v[k], list) else v[k] for k in ("old", "new"))
        by_edge.setdefault(edge, []).append(p)
    for (o, n), pins in sorted(by_edge.items(), key=lambda kv: str(kv[0])):
        lines.append(f"  {o} -> {n}: {', '.join(sorted(pins)[:12])}{' ...' if len(pins) > 12 else ''}")
    return "\n".join(lines)


def cmd_diff(a) -> int:
    """Connectivity diff (rename-tolerant) between the original and work schematics."""
    run = Run.resolve(a.run)
    run_netlist(run, "original")
    run_netlist(run, "work", force=True)
    old_nl = read_json(run.reports / "netlist-original.parsed.json")
    new_nl = read_json(run.reports / "netlist-work.parsed.json")
    content = diff_netlists(old_nl, new_nl)
    out = fresh_output(run.reports / "schematic-diff.json", run.path)
    write_json(out, content)
    summary_text = format_netlist_diff(content)
    if getattr(a, "json", False):
        print_json({**content, "result": str(out), "ok": True})
    else:
        print(summary_text)
    run.journal("diff", summary=summary_text.splitlines()[0] if summary_text else "")
    return 0


_GATE_DONE_RE = re.compile(
    r"^deep_review gate:\s*(\d+)\s+verified\s*\((\d+)\s+partial\),\s*(\d+)\s+quarantined$"
)


def _validate_gated_review(rc: int, stdout: str, path: Path, input_count: int) -> tuple[dict | None, str | None]:
    """Verify gate exit code, completion summary line, and output payload before publishing."""
    if rc not in (0, 1):
        return None, f"evidence gate exited {rc}"
    match = None
    for line in reversed((stdout or "").splitlines()):
        match = _GATE_DONE_RE.match(line.strip())
        if match:
            break
    if match is None:
        return None, f"evidence gate exited {rc} without a completion summary line"
    rep_verified, rep_partial, rep_quar = (int(match.group(i)) for i in (1, 2, 3))
    try:
        gated = read_json(path)
    except (OSError, ValueError) as exc:
        return None, f"evidence gate output unreadable: {exc}"
    if not isinstance(gated, dict) or not isinstance(gated.get("findings"), list) or not isinstance(gated.get("quarantined"), list):
        return None, "evidence gate output missing findings/quarantined lists"
    kept, quarantined = gated["findings"], gated["quarantined"]
    if len(kept) + len(quarantined) != input_count:
        return None, f"evidence gate count mismatch: {len(kept)} kept + {len(quarantined)} quarantined != {input_count} input"
    for f in kept:
        if (not isinstance(f, dict)
                or not (isinstance(f.get("finding_id"), str) and f["finding_id"].strip())
                or f.get("evidence_checked") not in ("full", "partial")):
            return None, "evidence gate kept finding missing finding_id or valid evidence_checked"
    for q in quarantined:
        if not isinstance(q, dict) or not (isinstance(q.get("quarantine_reason"), str) and q["quarantine_reason"].strip()):
            return None, "evidence gate quarantined finding missing quarantine_reason"
    partial_count = sum(1 for f in kept if f.get("evidence_checked") == "partial")
    if (len(kept), partial_count, len(quarantined)) != (rep_verified, rep_partial, rep_quar):
        return None, (f"evidence gate completion counts ({rep_verified} verified, {rep_partial} partial, "
                      f"{rep_quar} quarantined) disagree with output ({len(kept)}, {partial_count}, {len(quarantined)})")
    if (rc == 1) != (len(quarantined) >= 1):
        return None, f"evidence gate rc={rc} inconsistent with {len(quarantined)} quarantined finding(s)"
    return gated, None


def cmd_review_merge(a) -> int:
    """Merge per-group Deep Review findings and run kicad-happy's evidence gate.

    The gate re-reads every cited datasheet page (pdftotext) and quarantines
    findings whose quotes, anchors or computation scripts cannot be confirmed.
    """
    from . import review_plan
    run = Run.resolve(a.run)
    planned = review_plan.for_merge(run, getattr(a, "plan_id", None))
    adir = run.path / "analysis"
    manifest = read_json(adir / "manifest.json", {})
    current = manifest.get("current")
    if not current:
        die("no kicad-happy analysis run; run `kai happy <run>` first")
    findings, sources = [], {}
    parts = (planned[0].items() if planned else
             ((p.stem, read_json(p, {})) for p in sorted((adir / "deep_review.parts").glob("*.json"))))
    for group, data in parts:
        raw_items = data if isinstance(data, list) else (data.get("findings") if isinstance(data, dict) else None)
        items = raw_items if isinstance(raw_items, list) else []
        cleaned = []
        for f in items:
            if isinstance(f, dict):
                f = {k: v for k, v in f.items() if k not in ("finding_id", "evidence_checked", "quarantine_reason")}
                f.setdefault("detector", "deep_review")
                f["review_group"] = group
                evidence = f.get("evidence")
                citations = evidence.get("datasheet") if isinstance(evidence, dict) else None
                if isinstance(citations, list):
                    for citation in citations:
                        if isinstance(citation, dict):
                            mpn = citation.get("mpn")
                            if isinstance(mpn, str) and mpn.lower().endswith(".pdf"):
                                citation["mpn"] = mpn[:-4]
            cleaned.append(f)
        findings += cleaned
        sources[group] = len(cleaned)
    doc = {"schema_version": "1.0", "produced_for_run_id": current,
           "produced_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
           "findings": findings, "quarantined": []}
    out = adir / "deep_review.json"
    staged = fresh_output(adir / f".deep_review.{secrets.token_hex(8)}.tmp.json", run.path)
    ds_dir = run.project_files("work")["dir"] / "datasheets"
    try:
        write_json(staged, doc)
        rc, so, se, _ = run_cmd([VENV_PY, HAPPY / "skills" / "kicad" / "review" / "scripts" / "deep_review_gate.py",
                                 staged, "--analysis-dir", adir, "--datasheets-dir", ds_dir,
                                 "--project-dir", run.path], timeout=600, log=run.path / "logs" / "deep-review-gate.log")
        gated, err = _validate_gated_review(rc, so, staged, len(findings))
        if err is not None:
            summary = {
                "error": err, "gate_rc": rc, "groups": sources,
                "gate_output": so.strip() or se.strip()[-400:],
            }
            write_json(run.reports / "deep-review-summary.json", summary)
            run.journal("review-merge", ok=False, error=err, gate_rc=rc)
            print_json(summary)
            return rc if rc > 1 else 1
        if planned and review_plan.for_merge(run, a.plan_id)[1] != planned[1]:
            die("review submissions changed during evidence verification")
        replace_file(staged, out)
    finally:
        if os.path.lexists(staged):
            try:
                remove_file(staged)
            except OSError:
                pass
    from .export import review_bound_inputs
    kept, quarantined = gated["findings"], gated["quarantined"]
    by_sev: dict = {}
    for f in kept:
        sev = f.get("severity", "unknown")
        by_sev[sev] = by_sev.get(sev, 0) + 1
    summary = {
        "source": "kai review-merge",
        **({"review_plan": planned[1]} if planned else {}),
        "bound_inputs": review_bound_inputs(run),
        "groups": sources, "gate_output": so.strip() or se.strip()[-400:],
        "verified": len(kept), "verified_by_severity": by_sev,
        "partial_evidence": sum(1 for f in kept if f.get("evidence_checked") == "partial"),
        "quarantined": [{"summary": q.get("summary"), "group": q.get("review_group"),
                         "reason": q.get("quarantine_reason", "")[:300]} for q in quarantined],
        "errors": [f"{f.get('finding_id')}: {f.get('summary', '')}" for f in kept if f.get("severity") == "error"],
        "warnings": [f"{f.get('finding_id')}: {f.get('summary', '')}" for f in kept if f.get("severity") == "warning"],
    }
    write_json(run.reports / "deep-review-summary.json", summary)
    receipt = {}
    if planned:
        from .review_reuse import engine_digest
        receipt = {"plan_id": a.plan_id, "engine_sha256": engine_digest(),
                   "summary_sha256": sha256_file(run.reports / "deep-review-summary.json")}
    run.journal("review-merge", verified=len(kept), quarantined=len(quarantined), **receipt)
    print_json(summary)
    return 0
