"""PCB facts, DRC, net classes, metrics, integrity checks and critical-net classification."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from pathlib import Path

from .board_findings import (area_summary, cut_lands, land_text, lands_checked, pads_outside, rule_area_changes,
                             rule_areas)
from .core import KICAD_CLI, KICAD_PY, OPS, die, fresh_output, print_json, read_json, run_cmd, write_json
from .run import Run
from .profiles import run_profile
from .rules import _ZERO_UUID, ignoring_rules
from .schematic import summarize_violation_report


# --------------------------------------------------------------------------
# PCB facts, DRC, metrics, integrity
# --------------------------------------------------------------------------

# The facts layout kicad_ops.py writes (its FACTS_SCHEMA, recorded as "schema" in every facts file): facts of
# another version, or none (written before versioning), are made again from the board.
FACTS_SCHEMA = 6


def board_facts(pcb: Path, out: Path) -> dict:
    from .kicad_backend import get_backend
    out = fresh_output(out)  # kicad_ops writes a new file, never through a link at `out` or on the way in the run
    res = get_backend().facts(pcb, out, timeout=600, runner=run_cmd)
    if res.returncode != 0:
        die(f"facts failed for {pcb}: {res.stderr.strip()[-600:]}")
    return read_json(out)


def facts_current(facts) -> bool:
    """Whether stored facts were written by the current kicad_ops facts layout."""
    return isinstance(facts, dict) and facts.get("schema") == FACTS_SCHEMA


def load_facts(path: Path, pcb: Path, out: Path | None = None) -> dict:
    """The facts stored at `path` when they have the current layout (facts_current), else fresh facts of `pcb`
    (the board they were made from), written to `out` (default: `path`). For every reader of stored or cached
    facts: an older kicad_ops wrote fewer fields (arcs without mid, pads without shape or drill)."""
    facts = read_json(path)
    return facts if facts_current(facts) else board_facts(pcb, out or path)


def completed_drc_report(raw: Path, returncode: int) -> dict:
    """Read complete evidence only after successful DRC process completion."""
    if returncode != 0:
        die(f"incomplete DRC evidence: process failed (rc={returncode}): {raw}")
    from .pcb_drc_diff import validate_drc_report
    try:
        return validate_drc_report(read_json(raw), require_all_severities=True)
    except (ValueError, TypeError) as exc:
        die(f"incomplete DRC evidence: {raw}: {exc}")


def run_drc(pcb: Path, out_dir: Path, label: str, *, strict_evidence: bool = False) -> dict:
    raw = fresh_output(out_dir / f"drc-{label}.raw.json")  # in the active run; no stale raw file hides a failed DRC
    rc, _, err, secs = run_cmd(
        [KICAD_CLI, "pcb", "drc", "--format", "json", "--severity-all", "--severity-exclusions",
         "--schematic-parity", "--refill-zones", "--units", "mm", "--output", raw, pcb],
        timeout=1800, log=out_dir / f"drc-{label}.log")
    if not raw.exists() or (not strict_evidence and rc != 0):
        die(f"kicad-cli DRC failed (rc={rc}): {err.strip()[:400]}")
    report = completed_drc_report(raw, rc) if strict_evidence else read_json(raw)
    s = summarize_violation_report(report, "drc")
    s["seconds"] = round(secs, 1)
    write_json(out_dir / f"drc-{label}.json", s)
    return s


def netclass_widths(pro: Path) -> tuple[dict, list]:
    data = read_json(pro, {})
    ns = data.get("net_settings", {})
    classes = {c.get("name"): c for c in ns.get("classes", [])}
    patterns = [(p.get("pattern", ""), p.get("netclass")) for p in ns.get("netclass_patterns", []) or []]
    return classes, patterns


def _glob_to_re(pattern: str) -> re.Pattern:
    return re.compile("^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$")


def netclass_of(net: str, classes: dict, patterns: list) -> str:
    bare = net.lstrip("/")
    for pat, cls in patterns:
        rx = _glob_to_re(pat)
        if rx.match(net) or rx.match(bare):
            return cls
    return "Default"


def _mst_length(points: list) -> float:
    pts = list({(round(x, 4), round(y, 4)) for x, y in points})
    if len(pts) < 2:
        return 0.0
    in_tree = {0}
    best = {i: math.dist(pts[0], pts[i]) for i in range(1, len(pts))}
    total = 0.0
    while best:
        j = min(best, key=best.get)
        total += best.pop(j)
        in_tree.add(j)
        for k in best:
            d = math.dist(pts[j], pts[k])
            if d < best[k]:
                best[k] = d
    return total


def compute_metrics(facts: dict, pro: Path) -> dict:
    classes, patterns = netclass_widths(pro)
    zone_nets = {z["net"] for z in facts["zones"] if z["net"] and not z["keepout"]}
    nets: dict = {}

    def slot(name):
        return nets.setdefault(name, {"length": 0.0, "segments": 0, "vias": 0, "layers": set(),
                                      "min_width": None, "pads": []})
    for fp in facts["footprints"]:
        for pad in fp["pads"]:
            if pad["net"]:
                slot(pad["net"])["pads"].append(pad["pos"])
    per_layer: dict = {}
    for t in facts["tracks"]:
        if not t["net"]:
            continue
        s = slot(t["net"])
        s["length"] += t["length"]
        s["segments"] += 1
        s["layers"].add(t["layer"])
        s["min_width"] = t["width"] if s["min_width"] is None else min(s["min_width"], t["width"])
        per_layer[t["layer"]] = per_layer.get(t["layer"], 0.0) + t["length"]
    for v in facts["vias"]:
        if v["net"]:
            slot(v["net"])["vias"] += 1
    per_net, width_violations = {}, []
    for name, s in nets.items():
        mst = _mst_length(s["pads"])
        cls = netclass_of(name, classes, patterns)
        want = (classes.get(cls) or classes.get("Default") or {}).get("track_width")
        rec = {"length": round(s["length"], 3), "segments": s["segments"], "vias": s["vias"],
               "layers": sorted(s["layers"]), "pads": len(s["pads"]), "mst": round(mst, 3),
               "netclass": cls, "zone_net": name in zone_nets}
        if s["length"] > 0 and mst > 0 and name not in zone_nets:
            rec["detour"] = round(s["length"] / mst, 3)
        if want and s["min_width"] is not None and s["min_width"] + 1e-6 < want:
            rec["min_width"] = s["min_width"]
            width_violations.append({"net": name, "netclass": cls, "class_width": want,
                                     "min_width": s["min_width"]})
        per_net[name] = rec
    detours = [r["detour"] for r in per_net.values() if "detour" in r]
    return {
        "totals": {"track_length": round(sum(per_layer.values()), 3),
                   "segments": sum(1 for t in facts["tracks"] if t["net"]),
                   "vias": len(facts["vias"]), "per_layer_length": {k: round(v, 3) for k, v in per_layer.items()},
                   "routed_nets": sum(1 for r in per_net.values() if r["length"] > 0),
                   "mean_detour": round(sum(detours) / len(detours), 3) if detours else None,
                   "max_detour": max(detours) if detours else None},
        "width_semantics": "preferred-width/1",
        "preferred_width_deviations": width_violations,
        "netclass_width_violations": [],
        "per_net": per_net,
    }


def arc_nets(facts: dict) -> set:
    """Nets with arc tracks (drawn arcs or fillets); KiCad's DSN export turns every arc into a straight chord."""
    return {t["net"] for t in facts["tracks"] if t.get("kind") == "arc" and t["net"]}


def copper_items(facts: dict, via_form: bool = False) -> dict:
    """net -> set of track segments and vias (geometry identity). A via counts by its place, with `via_form` also by
    its size, drill and layers. integrity() leaves those out: no test shows that KiCad's session import keeps them."""
    out: dict = {}
    for t in facts["tracks"]:
        out.setdefault(t["net"], set()).add((t["layer"], tuple(t["start"]), tuple(t["end"]), t["width"],
                                               *([tuple(t["mid"])] if t.get("mid") else [])))
    for v in facts["vias"]:
        form = (v.get("width"), v.get("drill"), tuple(v.get("layers") or ())) if via_form else ()
        out.setdefault(v["net"], set()).add(("via", tuple(v["pos"]), *form))
    return out


def _by_kiid(items: list) -> dict:
    """KIID -> item, for the items whose KIID names one of them: neither missing, nil nor repeated."""
    count = Counter(i.get("id") for i in items)
    return {i["id"]: i for i in items if i.get("id") and i["id"] != _ZERO_UUID and count[i["id"]] == 1}


def item_label(name: str, uid: str | None) -> str:
    return f"{name} [{uid or 'no UUID'}]"


def _moved(a: dict, b: dict) -> bool:
    return math.dist(a["pos"], b["pos"]) > 1e-4 or abs((a["rot"] - b["rot"]) % 360) > 1e-3


def pair_footprints(base: dict, cand: dict) -> tuple[list, list, list]:
    """([(who, footprint of `base`, footprint of `cand`)], added, removed) by reference, whatever the KIID. Footprints
    that share a reference are told apart by KIID: `who` is {"ref", "id"} instead of {"ref"} and the names in added
    and removed are `REF [KIID]`. Where the KIID does not tell (missing, nil, repeated, or made up by KiCad on each
    load because the file has none), the same library part with the same value at the same place is the same one, and
    `who` has its "pos" too."""
    groups = defaultdict(lambda: ([], []))
    for side, facts in enumerate((base, cand)):
        for f in facts["footprints"]:
            groups[f["ref"]][side].append(f)
    pairs, added, removed = [], [], []
    for ref, (old, new) in sorted(groups.items()):
        if len(old) == len(new) == 1:
            pairs.append(({"ref": ref}, old[0], new[0]))
            continue
        repeated = max(len(old), len(new)) > 1
        a, b = _by_kiid(old), _by_kiid(new)
        both = sorted(a.keys() & b.keys())
        pairs += [({"ref": ref, "id": uid}, a[uid], b[uid]) for uid in both]
        old, new = ([f for f in side if f.get("id") not in both] for side in (old, new))
        for same_nets in (True, False):  # of copies at one place, those without a change first
            for f in list(new):
                twin = next((n for n, g in enumerate(old) if all(f[k] == g[k] for k in ("fpid", "layer", "value"))
                             and not _moved(g, f) and not (same_nets and pad_net_changes(g["pads"], f["pads"]))), None)
                if twin is not None:
                    pairs.append(({"ref": ref, "id": f.get("id"), "pos": f["pos"]}, old.pop(twin), f))
                    new = [g for g in new if g is not f]
        for names, left in ((removed, old), (added, new)):
            names += [item_label(ref, f.get("id")) if repeated else ref for f in left]
    return pairs, sorted(added), sorted(removed)


def pad_net_changes(before: list, after: list) -> dict:
    """What the nets of one footprint's pads became: {"pads": {pad: [old net, new net]}, "renumbered": [...],
    "uncertain": [...]}, empty without a change. None stands for no such pad, "" for a pad without a net. A pad is
    named by its number, or `number [KIID]` where the footprint has several of that number, one was renumbered from or
    to it, or it has none.

    Pads pair by KIID: `renumbered` holds those that got another number, {"id", "number": [old, new], "net": [old,
    new]}. Pads left over (added, removed, placed again, KIID missing or repeated) pair by number and equal place and
    net, then by a number that names one pad. `uncertain` lists, by number, the pads that cannot be told apart: their
    nets changed, or are the same set and may have been exchanged."""
    a, b = _by_kiid(before), _by_kiid(after)
    same = a.keys() & b.keys()
    renumbered = [{"id": uid, **{k: [a[uid][k], b[uid][k]] for k in ("number", "net")}}
                  for uid in sorted(same) if a[uid]["number"] != b[uid]["number"]]
    counts = [Counter(p["number"] for p in side) for side in (before, after)]
    single = {n for n in counts[0] | counts[1] if n and max(c[n] for c in counts) == 1} - {
        n for r in renumbered for n in r["number"]}

    def name(p):
        return p["number"] if p["number"] in single else item_label(p["number"] or "(unnumbered)", p["id"])
    pads = {name(a[uid]): [a[uid]["net"], b[uid]["net"]] for uid in same
            if a[uid]["number"] == b[uid]["number"] and a[uid]["net"] != b[uid]["net"]}
    left, uncertain = defaultdict(lambda: ([], [])), []
    for side, items in enumerate((before, after)):
        for p in items:
            if p.get("id") not in same:
                left[p["number"]][side].append(p)
    for number, (old, new) in sorted(left.items()):
        for p in list(new):
            if p.get("pos") and (twin := next((q for q in old if (q.get("pos"), q["net"]) == (p["pos"], p["net"])),
                                              None)):
                old.remove(twin)
                new.remove(p)
        nets = [sorted(p["net"] for p in side) for side in (old, new)]
        if nets[0] == nets[1] and len(set(nets[0])) < 2:
            continue
        if number in single:
            pads[number] = [side[0] if side else None for side in nets]
            continue
        known = all(p.get("id") in ids for side, ids in ((old, a), (new, b)) for p in side)
        if known and nets[0] != nets[1]:
            pads.update({name(p): [p["net"], None] for p in old})
            pads.update({name(p): [None, p["net"]] for p in new})
        else:
            uncertain.append({"pad": number or "(unnumbered)", "old": nets[0], "new": nets[1],
                              "why": "every UUID is new" if known else "UUIDs are missing or repeated"})
    return {**({"pads": dict(sorted(pads.items()))} if pads or renumbered or uncertain else {}),
            **({"renumbered": renumbered} if renumbered else {}), **({"uncertain": uncertain} if uncertain else {})}


def integrity(base: dict, cand: dict, protected_nets: set, ripped_nets: set | None = None) -> dict:
    """What routing must never change: parts, placement, pad nets, zones, existing copper.

    Existing copper of every net that was not deliberately ripped up must still be
    present (routers may add copper, never silently delete it). Protected nets
    must be exactly unchanged (no additions either).
    """
    issues = []
    pairs, added, removed = pair_footprints(base, cand)
    if added or removed:
        issues.append({"type": "footprint_set_changed", "added": added, "removed": removed})
    for who, b, c in pairs:
        for k in ("fpid", "layer", "value"):
            if b[k] != c[k]:
                issues.append({"type": f"footprint_{k}_changed", **who, "before": b[k], "after": c[k]})
        if _moved(b, c):
            issues.append({"type": "footprint_moved", **who, "before": [b["pos"], b["rot"]],
                           "after": [c["pos"], c["rot"]]})
        if diff := pad_net_changes(b["pads"], c["pads"]):
            changed = diff["pads"] or "renumbered" in diff or any(u["old"] != u["new"] for u in diff["uncertain"])
            issues.append({"type": "pad_net_changed" if changed else "pad_identity_uncertain", **who, **diff})
    zkey = lambda z: (z["net"], tuple(z["layers"]), z["keepout"], z["name"])  # noqa: E731
    if sorted(map(zkey, base["zones"])) != sorted(map(zkey, cand["zones"])):
        issues.append({"type": "zones_changed"})
    areas = rule_area_changes(base, cand)
    if any(areas.values()):
        issues.append({"type": "rule_areas_changed",
                       "areas": [e.get("text", e["area"]) for k in ("relaxed", "changed", "removed_with_owner")
                                 for e in areas[k]] + [f"added: {text}" for text in areas["added"]]})
    if set(base["nets"]) != set(cand["nets"]):
        issues.append({"type": "net_set_changed", "added": sorted(set(cand["nets"]) - set(base["nets"])),
                       "removed": sorted(set(base["nets"]) - set(cand["nets"]))})
    bc, cc = copper_items(base), copper_items(cand)
    ripped = ripped_nets or set()
    lost = {net: len(items - cc.get(net, set())) for net, items in bc.items()
            if net not in ripped and items - cc.get(net, set())}
    if lost:
        issues.append({"type": "existing_copper_removed", "nets": lost})
    for net in sorted(protected_nets):
        if bc.get(net, set()) != cc.get(net, set()):
            issues.append({"type": "protected_net_copper_changed", "net": net})
    return {"ok": not issues, "issues": issues}


def cmd_facts(a) -> int:
    run = Run.resolve(a.run)
    pf = run.project_files(a.target)
    out = run.reports / f"facts-{a.target}.json"
    if a.target == "work":
        from .check_inputs import binding, run_manifest
        from .project import inputs_unchanged
        inputs = run_manifest(run, "drc")
    facts = board_facts(pf["pcb"], out)
    if a.target == "work" and inputs_unchanged(run, inputs) and out.is_file():
        write_json(run.reports / "facts-work.inputs.json", binding(inputs, run.reports, FACTS_FILES))
    m = compute_metrics(facts, pf["pro"])
    write_json(run.reports / f"metrics-{a.target}.json", m)
    lands = cut_lands(facts)
    print_json({"facts": str(out), "copper_layers": facts["copper_layers"], "footprints": len(facts["footprints"]),
                "nets": len(facts["nets"]), "tracks": len(facts["tracks"]), "vias": len(facts["vias"]),
                "zones": [(z["net"], z["layers"], z["keepout"]) for z in facts["zones"]],
                "rule_areas": [area_summary(area) for area in rule_areas(facts)],
                "cut_lands": [land_text(land) for land in lands["numbered"]],
                "lands_checked": lands_checked(facts),  # numbered pads; those in neither land list are whole
                "cut_unnumbered_pads": [land_text(land) for land in lands["unnumbered"]],
                "pads_off_board": sorted({land["pad"] for land in lands["off_board"]}),
                "anchors_outside": pads_outside(facts),
                "pads_with_plated_holes": len(lands["plated"]),
                "has_board_outline": facts["has_board_outline"],  # False: cuts by the board edge were not measured
                "totals": m["totals"], "netclass_width_violations": m["netclass_width_violations"]})
    return 0


DRC_FILES = ["drc-work.json", "drc-work.raw.json"]  # what drc-work.inputs.json binds
FACTS_FILES = ["facts-work.json"]  # what facts-work.inputs.json binds


def _strict_drc(run: Run, a) -> int:
    from .acceptance import START_RESULT, since_start, strict_baseline, strict_start
    if a.target != "work":
        die("--strict checks the work board only")
    s = strict_baseline(run, strict_evidence=True, force=a.force)
    start = strict_start(run, s)
    print_json({"by_severity": dict(Counter(v["severity"] for v in s["violations"])),
                "by_type": dict(sorted(Counter(f"{v['severity']}:{v['type']}" for v in s["violations"]).items())),
                "excluded_by_type": dict(sorted(Counter(v["type"] for v in s["excluded"] + s["parity_excluded"])
                                                .items())),
                "ignored_checks": s["not_raised"], "raised": s["raised"],
                "ignoring_custom_rules": ignoring_rules(run.project_files("work")["pro"].with_suffix(".kicad_dru")),
                "unconnected_count": len(s["unconnected"]),
                "parity_count": len(s["parity"]), "violations_shown": s["violations"][: a.limit],
                "since_start": since_start(start, s) if start else None,  # None: no result of the unmodified copy
                "since_start_baseline": START_RESULT if start else None,
                "report": str(run.reports / "strict-drc-work-manual.json")})
    return 0


def cmd_drc(a) -> int:
    run = Run.resolve(a.run)
    pf = run.project_files(a.target)
    if not pf["pcb"].exists():
        die("no PCB in this project")
    if getattr(a, "strict", False):
        return _strict_drc(run, a)
    if a.target == "work":
        from .check_inputs import binding, run_manifest
        from .project import inputs_unchanged
        inputs = run_manifest(run, "drc")
    s = run_drc(pf["pcb"], run.reports, a.target)
    # Last, and only when the inputs held still: until then the files on disk match no binding.
    if a.target == "work" and inputs_unchanged(run, inputs) and all((run.reports / n).is_file() for n in DRC_FILES):
        write_json(run.reports / "drc-work.inputs.json", binding(inputs, run.reports, DRC_FILES))
    run.journal("drc", target=a.target, by_severity=s["by_severity"], unconnected=s["unconnected_count"],
                parity=s["parity_count"])
    brief = {k: s[k] for k in ("by_severity", "by_type", "excluded_by_type", "ignored_checks",
                                "unconnected_count", "parity_count")}
    brief["ignoring_custom_rules"] = ignoring_rules(pf["pro"].with_suffix(".kicad_dru"))
    brief["parity"] = s["parity"][: a.limit]
    brief["unconnected_by_net"] = dict(list(s["unconnected_by_net"].items())[: a.limit])
    brief["report"] = str(run.reports / f"drc-{a.target}.json")
    print_json(brief)
    return 0


# --------------------------------------------------------------------------
# critical nets (proposed by heuristics, confirmed by the reviewer)
# --------------------------------------------------------------------------

# (category, net-name regex, pin-function regex). Pin functions are KiCad pin
# names such as "SW_16"; the trailing "_<pin number>" is stripped before matching.
CRITICAL_RULES = [
    ("usb", re.compile(r"(^|[/_])(D[+\-]|DP|DM|CC[12])(_CONN)?$|USB_D|TXRTUNE|USB_VBUS", re.I),
     re.compile(r"^(D[+\-]|DP|DM|CC[12]|TXRTUNE)$", re.I)),
    ("rf", re.compile(r"ANT|(^|[/_])RF|LNA|(^|[/_])PA_|MATCH", re.I), re.compile(r"^(ANT|RF\w*)$", re.I)),
    ("clock", re.compile(r"XTAL|(^|[/_])X[CL][12]$|OSC|HFXO|LFXO|(?<!SWD)CLK", re.I),
     re.compile(r"^(XC[12]|XL[12]|XTAL\w*|OSC\w*|P\d\.\d+/XL[12])$", re.I)),
    ("switching", re.compile(r"(^|[/_])(SW|LX|BST|BTST|BOOT|PH)\d*$|(^|[/_])DCC$", re.I),
     re.compile(r"^(SW|LX\d*|BST|BTST|BOOT|L|DCC)$", re.I)),
    ("power", re.compile(r"VBUS|VSYS|SYS_OUT|(^|[/_])SYS$|VBAT|PMID|REGN|(^|[/_])\+?\d+V\d*$|VDD|(^|[/_])DEC[A-Z]|VCC|_5V$", re.I),
     re.compile(r"^(VBUS|SYS|BAT|PMID|REGN|VIN|VOUT|VOS|VDD\w*|VCC\w*|DEC\w*)$", re.I)),
]


def classify_nets(facts: dict, profile: dict | None = None) -> dict:
    """Heuristic proposal; the profile can add rules (`critical.extra`) or drop nets (`critical.ignore_regex`)."""
    crit = (profile or {}).get("critical") or {}
    rules = list(CRITICAL_RULES) + [
        (r.get("category", "custom"), re.compile(r.get("net_regex") or "(?!x)x", re.I),
         re.compile(r.get("pin_regex") or "(?!x)x", re.I)) for r in crit.get("extra", [])]
    ignore = re.compile(crit["ignore_regex"], re.I) if crit.get("ignore_regex") else None
    by_net: dict = {}
    pin_funcs: dict = {}
    for fp in facts["footprints"]:
        for pad in fp["pads"]:
            if pad["net"]:
                pin_funcs.setdefault(pad["net"], set()).add(f'{fp["ref"]}.{pad["number"]}:{pad["pinfunction"]}')
    zone_nets = {z["net"] for z in facts["zones"] if z["net"] and not z["keepout"]}
    for net in facts["nets"]:
        if net.startswith("unconnected-") or (ignore and ignore.search(net)):
            continue
        if net in zone_nets:
            by_net[net] = {"categories": ["zone"], "evidence": ["carried by copper zone; not autorouted"]}
            continue
        funcs = pin_funcs.get(net, set())
        for cat, name_rx, pin_rx in rules:
            hit_name = bool(name_rx.search(net))
            hit_pins = [f for f in funcs
                        if pin_rx.match(re.sub(r"_\d+$", "", f.split(":", 1)[1] or ""))]
            if hit_name or hit_pins:
                by_net.setdefault(net, {"categories": [], "evidence": []})
                by_net[net]["categories"].append(cat)
                by_net[net]["evidence"] += (["name"] if hit_name else []) + sorted(hit_pins)[:4]
    return by_net


def cmd_classify(a) -> int:
    run = Run.resolve(a.run)
    pf = run.project_files("work")
    facts = board_facts(pf["pcb"], run.reports / "facts-work.json")
    proposal = classify_nets(facts, run_profile(run))
    path = run.path / "critical-nets.json"
    current = read_json(path)
    if current and not a.overwrite:
        print_json({"existing": str(path), "note": "critical-nets.json exists; use --overwrite to replace",
                    "proposal": proposal})
        return 0
    data = {"status": "PROPOSED (review required: confirm, add or remove nets)",
            "policy": "Critical nets are excluded from bulk autorouting and from automatic optimization. "
                      "They are routed by hand or under explicit, reviewed constraints.",
            "nets": {n: v for n, v in sorted(proposal.items())}}
    write_json(path, data)
    run.journal("classify", count=len(proposal))
    print_json({"written": str(path), "critical_nets": {n: v["categories"] for n, v in proposal.items()}})
    return 0


UNCLASSIFIED = "critical nets were never classified (run `kai classify`): changes to them are not named"


def critical_classified(run: Run) -> bool:
    """Whether the run names its critical nets, as an object or a plain list (critical_set reads both). Until
    `kai classify` critical_set is empty because nobody looked."""
    return isinstance((read_json(run.path / "critical-nets.json") or {}).get("nets"), (dict, list))


def critical_set(run: Run) -> set:
    data = read_json(run.path / "critical-nets.json", {})
    return set(data.get("nets", {}))
