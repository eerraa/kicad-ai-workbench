"""Project rule comparison for AGENTS.md rule 3 (never relax ERC/DRC rules or add exceptions).

`rule_relaxations` is pure: it reads a base and a candidate .kicad_pro/.kicad_dru pair and returns data;
nothing is written. Layout as saved by KiCad 10:

- meta.version: the project file format version (3 for KiCad 10);
- erc: rule_severities {rule: "error"|"warning"|"ignore"}, pin_map (12x12 of 0 ok / 1 warning / 2 error),
  erc_exclusions;
- board.design_settings: rule_severities, rules {min_*: number, ...}, drc_exclusions, other settings;
- net_settings: classes [{name, clearance, track_width, ...}], netclass_patterns [{netclass, pattern}],
  netclass_assignments;
- exclusion entries are [key, comment] (older files: plain key strings); keys look like
  "type|x|y|uuid|uuid", so an exclusion KiCad re-anchors after its items moved keeps type and uuids.

A project file may leave settings out (KiCad's own new-project template has no `erc` section and
`rules: {}`); KiCad then uses its built-in defaults. Severities, the pin map, min_* board rules and net class
clearance/track_width are therefore compared as effective values: the explicit value, else KICAD10_DEFAULTS.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import tempfile
from collections import Counter, defaultdict, deque
from pathlib import Path

SEVERITY_RANK = {"ignore": 0, "warning": 1, "error": 2}
# ELECTRICAL_PINTYPE order of the ERC pin_map rows/columns.
PIN_TYPES = ("Input", "Output", "Bidirectional", "Tri-state", "Passive", "Free", "Unspecified", "Power input",
             "Power output", "Open collector", "Open emitter", "Unconnected")
_ZERO_UUID = "00000000-0000-0000-0000-000000000000"
_BAD = object()  # a section of the wrong type: reported as an error, not compared

_E, _W, _I = "error", "warning", "ignore"
# KiCad 10 built-in defaults for what a project file leaves out, from KiCad's source at tag 10.0.7
# (https://gitlab.com/kicad/code/kicad/-/tree/10.0.7), the version installed here.
KICAD10_DEFAULTS = {
    "source": "KiCad source, tag 10.0.7",
    # eeschema/erc/erc_settings.cpp (ERC_SETTINGS ctor: every code ERCE_FIRST..ERCE_LAST is error, then the
    # listed exceptions), keys from eeschema/erc/erc_item.cpp; pin_to_pin is ERCE_PIN_TO_PIN_WARNING.
    "erc_severities": {
        "bus_definition_conflict": _E, "bus_entry_needed": _E, "bus_to_bus_conflict": _E, "bus_to_net_conflict": _E,
        "different_unit_footprint": _E, "different_unit_net": _E, "duplicate_reference": _E,
        "duplicate_sheet_names": _E, "endpoint_off_grid": _W, "extra_units": _E, "field_name_whitespace": _W,
        "footprint_filter": _I, "footprint_link_issues": _W, "four_way_junction": _I, "ground_pin_not_ground": _W,
        "hier_label_mismatch": _E, "isolated_pin_label": _W, "label_dangling": _E, "label_multiple_wires": _W,
        "lib_symbol_issues": _W, "lib_symbol_mismatch": _W, "missing_bidi_pin": _W, "missing_input_pin": _W,
        "missing_power_pin": _E, "missing_unit": _W, "multiple_net_names": _W, "net_not_bus_member": _W,
        "no_connect_connected": _W, "no_connect_dangling": _W, "pin_not_connected": _E, "pin_not_driven": _E,
        "pin_to_pin": _W, "power_pin_not_driven": _E, "same_local_global_label": _W,
        "same_local_global_power": _W, "similar_label_and_power": _W, "similar_labels": _W, "similar_power": _W,
        "simulation_model_issue": _I, "single_global_label": _I, "stacked_pin_name": _W, "unannotated": _E,
        "unconnected_wire_endpoint": _W, "undefined_netclass": _E, "unit_value_mismatch": _E,
        "unresolved_variable": _E, "wire_dangling": _E,
    },
    # eeschema/erc/erc_settings.cpp m_defaultPinMap (0 OK, 1 WARNING, 2 PP_ERROR), PIN_TYPES order.
    "erc_pin_map": [
        [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 2],
        [0, 2, 0, 1, 0, 0, 1, 0, 2, 2, 2, 2],
        [0, 0, 0, 0, 0, 0, 1, 0, 1, 0, 1, 2],
        [0, 1, 0, 0, 0, 0, 1, 1, 2, 1, 1, 2],
        [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 2],
        [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2],
        [1, 1, 1, 1, 1, 0, 1, 1, 1, 1, 1, 2],
        [0, 0, 0, 1, 0, 0, 1, 0, 0, 0, 0, 2],
        [0, 2, 1, 2, 0, 0, 1, 0, 2, 2, 2, 2],
        [0, 2, 0, 1, 0, 0, 1, 0, 2, 0, 0, 2],
        [0, 2, 1, 1, 0, 0, 1, 0, 2, 0, 0, 2],
        [2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2],
    ],
    # pcbnew/board_design_settings.cpp (BOARD_DESIGN_SETTINGS ctor), keys from pcbnew/drc/drc_item.cpp.
    "drc_severities": {
        "annular_width": _E, "clearance": _E, "connection_width": _W, "copper_edge_clearance": _E,
        "copper_sliver": _W, "courtyards_overlap": _E, "creepage": _E, "diff_pair_gap_out_of_range": _E,
        "diff_pair_uncoupled_length_too_long": _E, "drill_out_of_range": _E, "duplicate_footprints": _W,
        "extra_footprint": _W, "footprint": _E, "footprint_filters_mismatch": _I,
        "footprint_symbol_field_mismatch": _W, "footprint_symbol_mismatch": _W, "footprint_type_mismatch": _I,
        "hole_clearance": _E, "hole_to_hole": _W, "holes_co_located": _W, "invalid_outline": _E,
        "isolated_copper": _W, "item_on_disabled_layer": _E, "items_not_allowed": _E, "length_out_of_range": _E,
        "lib_footprint_issues": _W, "lib_footprint_mismatch": _W, "malformed_courtyard": _E,
        "microvia_drill_out_of_range": _E, "mirrored_text_on_front_layer": _W, "missing_courtyard": _I,
        "missing_footprint": _W, "missing_tuning_profile": _W, "net_conflict": _W,
        "nonmirrored_text_on_back_layer": _W, "npth_inside_courtyard": _E, "padstack": _W,
        "pth_inside_courtyard": _E, "shorting_items": _E, "silk_edge_clearance": _W, "silk_over_copper": _W,
        "silk_overlap": _W, "skew_out_of_range": _E, "solder_mask_bridge": _E, "starved_thermal": _E,
        "text_height": _W, "text_on_edge_cuts": _E, "text_thickness": _W, "through_hole_pad_without_hole": _E,
        "too_many_vias": _E, "track_angle": _E, "track_dangling": _W, "track_not_centered_on_via": _I,
        "track_on_post_machined_layer": _E, "track_segment_length": _E, "track_width": _E, "tracks_crossing": _E,
        "tuning_profile_track_geometries": _I, "unconnected_items": _E, "unresolved_variable": _E,
        "via_dangling": _W, "zones_intersect": _E,
    },
    # mm; pcbnew/board_design_settings.cpp ctor with include/board_design_settings.h DEFAULT_*. The design
    # settings keep their ctor value for a missing key (m_resetParamsIfMissing = false), so
    # min_via_annular_width is (DEFAULT_VIASMINSIZE - DEFAULT_MINTHROUGHDRILL) / 2, not its PARAM default.
    "board_rules": {
        "min_clearance": 0.0, "min_connection": 0.0, "min_copper_edge_clearance": 0.5, "min_groove_width": 0.0,
        "min_hole_clearance": 0.25, "min_hole_to_hole": 0.25, "min_microvia_diameter": 0.2,
        "min_microvia_drill": 0.1, "min_resolved_spokes": 2, "min_silk_clearance": 0.0, "min_text_height": 0.8,
        "min_text_thickness": 0.08, "min_through_hole_diameter": 0.3, "min_track_width": 0.2,
        "min_via_annular_width": 0.1, "min_via_diameter": 0.5,
    },
    # mm; common/netclass.cpp DEFAULT_CLEARANCE / DEFAULT_TRACK_WIDTH, used for the Default class
    # (common/project/net_settings.cpp); another class without a value takes the Default class's.
    "default_netclass": {"clearance": 0.2, "track_width": 0.2},
}
_NETCLASS_FLOORS = ("clearance", "track_width")


class _Result:
    def __init__(self):
        self.relaxed: list[str] = []
        self.changed: list[str] = []
        self.errors: list[str] = []


def rule_relaxations(base_pro, base_dru, cand_pro, cand_dru) -> dict:
    """{"relaxed": [...], "changed": [...], "errors": [...]} of the candidate's rules versus the base.

    `relaxed` holds only changes that are unambiguously looser: a lowered ERC/DRC severity or ERC pin_map
    entry; an ERC/DRC exclusion the base lacks; a decreased board rule min_*; a removed net class or a
    decreased net class clearance/track_width; a removed .kicad_dru custom rule. Severities, the pin map,
    min_* rules and net class clearance/track_width compare effective values (explicit, else KiCad 10's
    default), so removing a value, setting a min_* or net class value to null or starting from a minimal file
    counts as what KiCad will use. Every other difference in these sections (tightening included) is in
    `changed`, for human review. A missing file counts as empty.

    `errors` names unreadable input ("cannot read rule file <path>: ..."): invalid UTF-8 or JSON, a top
    level or section of the wrong type, an ERC/DRC severity other than "error"/"warning"/"ignore" (KiCad
    stops reading severities at such a value), unbalanced .kicad_dru. The comparison is then incomplete, so each
    error is listed at the start of `relaxed` too: a caller that refuses on `relaxed` fails closed.
    Strings are human-readable; nothing is written.
    """
    r = _Result()
    b, c = _load_pro(base_pro, r.errors), _load_pro(cand_pro, r.errors)
    if b is not None and c is not None:
        bv, cv = _version(b), _version(c)
        if bv != cv:
            r.changed.append(f"project file format version (meta.version): {_show(bv)} -> {_show(cv)}")
        try:
            _compare_pro(b, c, base_pro, cand_pro, r)
        except RecursionError:
            r.errors.append(_err(cand_pro, "nested too deeply to compare"))
    _custom_rules(base_dru, cand_dru, r)
    errors = list(dict.fromkeys(r.errors))
    return {"relaxed": errors + r.relaxed, "changed": r.changed, "errors": errors}


def _compare_pro(b: dict, c: dict, base_pro, cand_pro, r: _Result) -> None:
    def pair(dotted: str, kind: type):
        return _part(b, dotted, kind, base_pro, r.errors), _part(c, dotted, kind, cand_pro, r.errors)

    _severities("ERC", *pair("erc.rule_severities", dict), KICAD10_DEFAULTS["erc_severities"], base_pro, cand_pro,
                r)
    _pin_map(*pair("erc.pin_map", list), r)
    _exclusions("ERC", *pair("erc.erc_exclusions", list), r)
    _rest("erc", *pair("erc", dict), ("rule_severities", "pin_map", "erc_exclusions"), r)
    _severities("DRC", *pair("board.design_settings.rule_severities", dict), KICAD10_DEFAULTS["drc_severities"],
                base_pro, cand_pro, r)
    _board_rules(*pair("board.design_settings.rules", dict), r)
    _exclusions("DRC", *pair("board.design_settings.drc_exclusions", list), r)
    _rest("board.design_settings", *pair("board.design_settings", dict), ("rule_severities", "rules", "drc_exclusions"),
          r)
    _net_classes(*pair("net_settings.classes", list), base_pro, cand_pro, r)
    _patterns(*pair("net_settings.netclass_patterns", list), r)
    _rest("net_settings", *pair("net_settings", dict), ("classes", "netclass_patterns"), r)


def _err(path, problem: str) -> str:
    return f"cannot read rule file {path}: {problem}"


def _type(v) -> str:
    if v is None:
        return "null"
    return {dict: "an object", list: "an array", str: "a string", bool: "a boolean"}.get(type(v), "a number")


def _part(doc: dict, dotted: str, kind: type, path, errors: list):
    """doc[a][b]... for "a.b"; absent or null counts as empty; any other type is an error (_BAD)."""
    cur, seen = doc, []
    for k in dotted.split("."):
        if not isinstance(cur, dict):
            errors.append(_err(path, f"{'.'.join(seen)} is {_type(cur)}, expected an object"))
            return _BAD
        cur = cur.get(k)
        seen.append(k)
        if cur is None:
            return kind()
    if not isinstance(cur, kind):
        errors.append(_err(path, f"{dotted} is {_type(cur)}, expected {'an object' if kind is dict else 'an array'}"))
        return _BAD
    return cur


def _load_pro(path, errors: list) -> dict | None:
    if path is None or not Path(path).exists():
        return {}
    try:
        data = json.loads(Path(path).read_bytes().decode("utf-8-sig"))
    except UnicodeDecodeError:
        errors.append(_err(path, "not valid UTF-8"))
        return None
    except (ValueError, RecursionError) as exc:
        errors.append(_err(path, f"not valid JSON ({str(exc)[:120]})"))
        return None
    except OSError as exc:
        errors.append(_err(path, f"{type(exc).__name__}: {exc}"))
        return None
    if not isinstance(data, dict):
        errors.append(_err(path, f"top level is {_type(data)}, expected an object"))
        return None
    return data


def _version(doc: dict):
    meta = doc.get("meta")
    return meta.get("version") if isinstance(meta, dict) else None


def _show(v, limit: int = 120) -> str:
    if v is None:
        return "(absent)"
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, sort_keys=True)
    return s if len(s) <= limit else s[:limit - 3] + "..."


def _disp(d: dict, k) -> str:
    """Value of d[k] for a report line, telling an absent key from an explicit null."""
    if k not in d:
        return "(absent)"
    return "null" if d[k] is None else _show(d[k])


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _eff_disp(d: dict, k, eff, explicit: bool, source: str = "KiCad default") -> str:
    """A report value: the explicit one, or what was written (absent/null/invalid) plus what KiCad uses."""
    if explicit:
        return _show(d[k])
    return _disp(d, k) if eff is None else f"{_disp(d, k)} ({source} {_show(eff)})"


def _unreadable_severities(label: str, sev: dict, path, r: _Result) -> bool:
    """KiCad reads rule_severities key by key and stops at a value it cannot read, so every later severity,
    explicit or not, keeps its default: one bad value silently changes others. Any value other than "error",
    "warning" or "ignore" therefore makes the file unreadable here (fails closed)."""
    bad = sorted(k for k, v in sev.items() if not (isinstance(v, str) and v in SEVERITY_RANK))
    for k in bad:
        v = sev[k]
        r.errors.append(_err(path, f"{label} severity {k} is {repr(v) if isinstance(v, str) else _type(v)}, not "
                                   '"error", "warning" or "ignore": KiCad cannot read it and stops reading '
                                   "rule_severities there, so later severities keep their defaults"))
    return bool(bad)


def _severities(label: str, base, cand, defaults: dict, base_path, cand_path, r: _Result) -> None:
    if base is _BAD or cand is _BAD:
        return
    if _unreadable_severities(label, base, base_path, r) | _unreadable_severities(label, cand, cand_path, r):
        return
    if label == "DRC":  # KiCad 8's key, still read when hole_to_hole is absent (board_design_settings.cpp)
        base, cand = ({**d, "hole_to_hole": d["hole_near_hole"]}
                      if "hole_to_hole" not in d and "hole_near_hole" in d else d
                      for d in (base, cand))
    for k in sorted(set(base) | set(cand) | set(defaults)):
        default = defaults.get(k)
        b, c = base.get(k, default), cand.get(k, default)
        if b == c:
            continue
        line = f"{label} severity {k}: {_eff_disp(base, k, b, k in base)} -> {_eff_disp(cand, k, c, k in cand)}"
        rank_b = SEVERITY_RANK.get(b) if isinstance(b, str) else None
        rank_c = SEVERITY_RANK.get(c) if isinstance(c, str) else None
        (r.relaxed if rank_b is not None and rank_c is not None and rank_c < rank_b else r.changed).append(line)


_PIN_LEVEL = {0: "ok", 1: "warning", 2: "error", 3: "unconnected"}  # PIN_ERROR (erc_settings.h)


def _effective_pin_map(raw) -> tuple[list[list[int]], bool]:
    """(the pin map KiCad uses, whether `raw` was read as written) following ERC_SETTINGS' loader: a map
    that is not 12 rows stays the default; reading stops at the first row that is not 12 entries; an entry
    that is not an integer 0..3 keeps its default."""
    m = [row[:] for row in KICAD10_DEFAULTS["erc_pin_map"]]
    n = len(m)
    if not raw:
        return m, True
    if not isinstance(raw, list) or len(raw) != n:
        return m, False
    clean = True
    for i, row in enumerate(raw):
        if not isinstance(row, list) or len(row) != n:
            return m, False
        for j, v in enumerate(row):
            if type(v) is int and 0 <= v <= 3:
                m[i][j] = v
            else:
                clean = False
    return m, clean


def _pin_map(base, cand, r: _Result) -> None:
    if base is _BAD or cand is _BAD:
        return
    (bm, b_ok), (cm, c_ok) = _effective_pin_map(base), _effective_pin_map(cand)
    for side, raw, ok in (("base", base, b_ok), ("candidate", cand, c_ok)):
        if not ok:
            r.changed.append(f"ERC pin_map of the {side} is not a 12x12 map of 0..3: KiCad uses its defaults "
                             f"for what it cannot read ({_show(raw, 60)})")
    for i, row in enumerate(bm):
        for j, b in enumerate(row):
            c = cm[i][j]
            if b == c or (j < i and (bm[j][i], cm[j][i]) == (b, c)):
                continue  # unchanged, or the mirror cell of a pin pair already reported (the map is symmetric)
            names = "/".join(PIN_TYPES[k] for k in (i, j))
            line = f"ERC pin_map {names} [{i}][{j}]: {_PIN_LEVEL[b]} -> {_PIN_LEVEL[c]}"
            (r.relaxed if b <= 2 and c < b else r.changed).append(line)


def _exclusion_entries(entries) -> list[tuple[str, object]]:
    out = []
    for e in entries or []:
        if isinstance(e, list) and e:
            out.append((str(e[0]), e[1] if len(e) > 1 else None))
        else:
            out.append((str(e), None))
    return out


def _anchor(key: str):
    """(type, item uuids) of a "type|x|y|uuid|..." key, ignoring the position; None when it names no item."""
    parts = key.split("|")
    if len(parts) < 4 or not all(re.fullmatch(r"-?\d+", p) for p in parts[1:3]):
        return None
    uuids = tuple(parts[3:])
    return (parts[0], uuids) if any(u and u != _ZERO_UUID for u in uuids) else None


def _exclusions(label: str, base, cand, r: _Result) -> None:
    if base is _BAD or cand is _BAD:
        return
    b, c = _exclusion_entries(base), _exclusion_entries(cand)
    b_keys: dict = defaultdict(deque)
    for k, comment in b:
        b_keys[k].append(comment)
    rest_c = []
    for k, comment in c:  # exact key: same exclusion (maybe a new comment)
        if b_keys.get(k):
            old = b_keys[k].popleft()
            if old != comment:
                r.changed.append(f"{label} exclusion comment changed: {k}: {_show(old)} -> {_show(comment)}")
        else:
            rest_c.append((k, comment))
    rest_b = [k for k, cms in b_keys.items() for _cm in cms]
    by_anchor: dict = defaultdict(deque)  # anchor -> indexes into rest_b, so matching stays linear
    for i, k in enumerate(rest_b):
        a = _anchor(k)
        if a is not None:
            by_anchor[a].append(i)
    matched = set()
    for k, comment in rest_c:  # same rule and items at a new position: KiCad re-anchored it
        a = _anchor(k)
        hits = by_anchor.get(a) if a is not None else None
        if hits:
            i = hits.popleft()
            matched.add(i)
            r.changed.append(f"{label} exclusion re-anchored (same rule and items, new position): {rest_b[i]} -> {k}")
        else:
            r.relaxed.append(f"{label} exclusion added: {k}" + (f" ({_show(comment)})" if comment else ""))
    for i, k in enumerate(rest_b):
        if i not in matched:
            r.changed.append(f"{label} exclusion removed: {k}")


def _board_rules(base, cand, r: _Result) -> None:
    if base is _BAD or cand is _BAD:
        return
    defaults = KICAD10_DEFAULTS["board_rules"]
    for k in sorted(set(base) | set(cand) | set(defaults)):
        if not k.startswith("min_"):
            if base.get(k) != cand.get(k) or (k in base) != (k in cand):
                r.changed.append(f"DRC board rule {k}: {_disp(base, k)} -> {_disp(cand, k)}")
            continue
        # A missing or non-numeric min_* keeps KiCad's default (board_design_settings.cpp).
        b = base[k] if _num(base.get(k)) else defaults.get(k)
        c = cand[k] if _num(cand.get(k)) else defaults.get(k)
        line = (f"DRC board rule {k}: {_eff_disp(base, k, b, _num(base.get(k)))} -> "
                f"{_eff_disp(cand, k, c, _num(cand.get(k)))}")
        if b is None or c is None:  # a key KiCad 10 does not know, absent or not a number on one side
            if base.get(k) != cand.get(k) or (k in base) != (k in cand):
                r.changed.append(line)
        elif b != c:
            (r.relaxed if c < b else r.changed).append(line)


def _classes_by_name(classes: list, path, r: _Result) -> dict:
    out = {}
    for i, nc in enumerate(classes):
        if not isinstance(nc, dict) or not isinstance(nc.get("name"), str):
            r.errors.append(_err(path, f"net_settings.classes[{i}] is not an object with a string name"))
            continue
        out[nc["name"]] = nc
    return out


def _net_classes(base, cand, base_path, cand_path, r: _Result) -> None:
    if base is _BAD or cand is _BAD:
        return
    b, c = _classes_by_name(base, base_path, r), _classes_by_name(cand, cand_path, r)
    for name in sorted(set(b) - set(c) - {"Default"}):  # its nets fall back to the Default class
        r.relaxed.append(f"net class removed: {name}")
    for name in sorted(set(c) - set(b) - {"Default"}):
        r.changed.append(f"net class added: {name}")

    def effective(classes: dict, name: str, field: str):
        """Own number, else (another class) the Default class's, else KiCad's Default class value."""
        own = classes.get(name, {}).get(field)
        if _num(own):
            return own, True, ""
        if name != "Default":
            return effective(classes, "Default", field)[0], False, "from Default class:"
        return KICAD10_DEFAULTS["default_netclass"][field], False, "KiCad default"

    for name in sorted((set(b) & set(c)) | {"Default"}):
        bc, cc = b.get(name, {}), c.get(name, {})
        for field in sorted((set(bc) | set(cc) | set(_NETCLASS_FLOORS)) - {"name"}):
            if field not in _NETCLASS_FLOORS:
                if bc.get(field) != cc.get(field) or (field in bc) != (field in cc):
                    r.changed.append(f"net class {name} {field}: {_disp(bc, field)} -> {_disp(cc, field)}")
                continue
            (bv, b_own, b_src), (cv, c_own, c_src) = effective(b, name, field), effective(c, name, field)
            if bv != cv:
                line = (f"net class {name} {field}: {_eff_disp(bc, field, bv, b_own, b_src)} -> "
                        f"{_eff_disp(cc, field, cv, c_own, c_src)}")
                (r.relaxed if cv < bv else r.changed).append(line)


def _patterns(base, cand, r: _Result) -> None:
    """Content and order: KiCad applies netclass_patterns in list order, so a reordering is reported too."""
    if base is _BAD or cand is _BAD or base == cand:
        return
    b = Counter(json.dumps(p, sort_keys=True, ensure_ascii=False) for p in base)
    c = Counter(json.dumps(p, sort_keys=True, ensure_ascii=False) for p in cand)
    for k in sorted((c - b).elements()):
        r.changed.append(f"net class pattern added: {_show(k)}")
    for k in sorted((b - c).elements()):
        r.changed.append(f"net class pattern removed: {_show(k)}")
    if b == c:
        r.changed.append(f"net class pattern order changed: {_show(base, 200)} -> {_show(cand, 200)}")


def _rest(path: str, base, cand, handled: tuple, r: _Result) -> None:
    if base is _BAD or cand is _BAD:
        return
    for k in sorted((set(base) | set(cand)) - set(handled)):
        _diff(f"{path}.{k}", base.get(k), cand.get(k), r.changed)


def _diff(path: str, b, c, changed: list) -> None:
    if b == c:
        return
    if isinstance(b, dict) and isinstance(c, dict):
        for k in sorted(set(b) | set(c)):
            _diff(f"{path}.{k}", b.get(k), c.get(k), changed)
    else:
        changed.append(f"{path}: {_show(b)} -> {_show(c)}")


# --------------------------------------------------------------------------
# .kicad_dru custom rules: compared form by form; a removed rule is `relaxed`, every other difference `changed`
# --------------------------------------------------------------------------

def _top_forms(text: str) -> tuple[list[str], bool]:
    """(top-level s-expressions with comments dropped and whitespace normalised, strings kept verbatim;
    whether parentheses and strings are balanced)."""
    forms, buf, depth, in_str, i, stray = [], [], 0, False, 0, False
    while i < len(text):
        ch = text[i]
        if in_str:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 1
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
            buf.append(ch)
        elif ch == "#":
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        elif ch == "(":
            if depth == 0 and buf:
                forms.append("".join(buf))
                buf = []
            depth += 1
            buf.append(ch)
        elif ch == ")":
            if buf and buf[-1] == " ":
                buf.pop()
            buf.append(ch)
            depth -= 1
            stray = stray or depth < 0
            if depth <= 0:
                forms.append("".join(buf))
                buf, depth = [], 0
        elif ch.isspace():
            if depth == 0 and buf:
                forms.append("".join(buf))
                buf = []
            elif depth > 0 and buf and buf[-1] not in " (":
                buf.append(" ")
        else:
            buf.append(ch)
        i += 1
    balanced = not stray and not in_str and depth == 0
    if buf:
        forms.append("".join(buf))
    return forms, balanced


def _dru_forms(path, errors: list) -> dict[str, str] | None:
    text = ""
    if path is not None and Path(path).exists():
        try:
            text = Path(path).read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            errors.append(_err(path, "not valid UTF-8"))
            return None
        except OSError as exc:
            errors.append(_err(path, f"{type(exc).__name__}: {exc}"))
            return None
    forms, balanced = _top_forms(text)
    if not balanced:
        errors.append(_err(path, "unbalanced parentheses or unterminated string"))
        return None
    out: dict[str, str] = {}
    used: dict[str, int] = {}  # key -> last suffix number, so duplicate names cost O(1) each
    for form in forms:
        m = re.match(r'\(rule ("(?:[^"\\]|\\.)*"|[^\s()]+)', form)
        if m:
            key = "custom rule " + m.group(1).strip('"')
        else:
            h = re.match(r"\(([^\s()]+)", form)
            key = h.group(1) if h else form
        n = used.get(key, 0) + 1
        unique = key if n == 1 else f"{key} #{n}"
        while unique in out:  # a rule literally named "<key> #<n>": skipped once, then never again
            n += 1
            unique = f"{key} #{n}"
        used[key] = n
        out[unique] = form
    return out


def _custom_rules(base_dru, cand_dru, r: _Result) -> None:
    b, c = _dru_forms(base_dru, r.errors), _dru_forms(cand_dru, r.errors)
    if b is None or c is None:
        return
    for k in sorted(set(c) - set(b)):
        r.changed.append(f".kicad_dru {k} added: {_show(c[k])}")
    for k in sorted(set(b) - set(c)):
        # A custom rule only adds constraints, so dropping one is looser; other forms (version) are not rules.
        (r.relaxed if k.startswith("custom rule ") else r.changed).append(f".kicad_dru {k} removed: {_show(b[k])}")
    for k in sorted(set(b) & set(c)):
        if b[k] != c[k]:
            r.changed.append(f".kicad_dru {k} modified: {_show(b[k])} -> {_show(c[k])}")


def ignoring_rules(dru: Path) -> list[str]:
    """Custom rules of a .kicad_dru with (severity ignore), each with its constraints. KiCad drops what such a rule
    decides, in strict DRC too, and reports it nowhere. A file that cannot be read is listed as that."""
    errors: list[str] = []
    out = []
    for name, form in (_dru_forms(dru, errors) or {}).items():
        code = re.sub(r'"(?:[^"\\]|\\.)*"', '""', form)  # conditions and names are strings
        if name.startswith("custom rule ") and "(severity ignore)" in code:
            constraints = dict.fromkeys(re.findall(r"\(constraint ([^\s()]+)", code))
            out.append(f"{name.removeprefix('custom rule ')}: {', '.join(constraints) or 'no constraint'}")
    return out + errors


# --------------------------------------------------------------------------
# Mid-run rule baseline refresh (`kai rules refresh`, CLI-only, project runs)
# --------------------------------------------------------------------------

RULES_BASELINE_DIR = "rules-baseline"
RULES_BASELINE_SCHEMA = "kai.rules-baseline/1"
_RULE_ROLES = ("pro", "dru")
_SHA_FIELDS = ("before_sha256", "after_sha256", "work_before_sha256", "verified_work_after_sha256")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class RuleBaselineError(ValueError):
    """Fail-closed error when rules-baseline/ records are incomplete, tampered, or diverge from source."""


class RuleSourceDrift(RuleBaselineError):
    """The records are sound, but the live source rule file `rel` is not the one they adopted."""

    def __init__(self, rel: str, text: str):
        super().__init__(text)
        self.rel = rel


def _sha(value, what: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise RuleBaselineError(f"invalid SHA-256 for {what}: {value!r}")
    return value


def _rule_rels(run) -> dict[str, str]:
    proj_rel, name = run.meta["project_rel_dir"], run.meta["project_name"]
    return {r: f"{proj_rel}/{name}.kicad_{r}" for r in _RULE_ROLES}


def _read_optional(path: Path) -> tuple[bytes | None, str | None]:
    if not path.is_file():
        return None, None
    data = path.read_bytes()
    return data, hashlib.sha256(data).hexdigest()


def _json_diff_keys(a, b, prefix: str = "") -> list[str]:
    if a == b:
        return []
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[str] = []
        for k in sorted(set(a) | set(b)):
            p = f"{prefix}.{k}" if prefix else str(k)
            if k not in a or k not in b:
                out.append(p)
            else:
                out.extend(_json_diff_keys(a[k], b[k], p))
        return out
    return [prefix or "<root>"]


def _conflict_summary(role: str, base_path: Path, work_path: Path) -> str:
    errs: list[str] = []
    loader = _load_pro if role == "pro" else _dru_forms
    b, w = loader(base_path, errs), loader(work_path, errs)
    if b is None or w is None or errs:
        return errs[0] if errs else f"<unreadable .kicad_{role}>"
    keys = (_json_diff_keys(b, w) if role == "pro"
            else sorted(k for k in set(b) | set(w) if b.get(k) != w.get(k)))
    if not keys:
        return "(formatting/whitespace only)" if role == "pro" else "(comments/whitespace only)"
    return ", ".join(keys[:20]) + (f" (+{len(keys) - 20} more)" if len(keys) > 20 else "")


def _original_rule_state(run) -> tuple[dict[str, Path], dict[str, str], dict[str, str | None]]:
    from .core import entry_problem, inside_unlinked, sha256_file
    from .project import _manifest

    orig_root = run.tree("original")
    rels = _rule_rels(run)
    paths = {r: orig_root / rel for r, rel in rels.items()}
    for r, p in paths.items():
        if not inside_unlinked(p, orig_root) or entry_problem(p):
            raise RuleBaselineError(f"original rule file is unsafe: {p}")
        if r == "pro" and not p.is_file():
            raise RuleBaselineError(f"original project file missing: {p}")
    shas = {r: sha256_file(p) if p.is_file() else None for r, p in paths.items()}
    manifest, problems = _manifest(run)
    if problems:
        raise RuleBaselineError(f"source-manifest.json unusable: {'; '.join(problems[:3])}")
    for r, rel in rels.items():
        if manifest.get(rel) != shas[r]:
            raise RuleBaselineError(f"original {rel} does not match source-manifest.json")
    return paths, rels, shas


def load_rules_baseline(run, *, verify_source: bool = True, pending_apply: dict | None = None) -> dict | None:
    """Validate <run>/rules-baseline/001..K (fail-closed) and return latest baseline state, or None if absent."""
    from .core import entry_problem, inside_unlinked, read_json, sha256_file
    from .project import source_root_problem
    from .source_apply import _hash, post_refresh_applies, safe_path

    base = run.path / RULES_BASELINE_DIR
    if not os.path.lexists(base):
        return None
    if run.kind != "project":
        raise RuleBaselineError("rules-baseline/ is not allowed in a library run")
    if not inside_unlinked(base, run.path) or (problem := entry_problem(base, folder=True)):
        raise RuleBaselineError(f"{RULES_BASELINE_DIR}/ {problem or 'is not inside the run'}")
    if not base.is_dir():
        raise RuleBaselineError(f"{RULES_BASELINE_DIR}/ is not a folder")
    entries = sorted(base.iterdir(), key=lambda p: p.name)
    if not entries:
        raise RuleBaselineError(f"{RULES_BASELINE_DIR}/ exists with no baseline records")
    if problem := source_root_problem(run.meta):
        raise RuleBaselineError(problem)
    prev_paths, rels, prev_shas = _original_rule_state(run)
    name = run.meta["project_name"]
    source_root = str(Path(run.meta["source_root"]))
    accepted_len = len(run.meta.get("accepted") or [])
    prev_accepted = 0
    records: list[dict] = []
    refreshed_roles: set[str] = set()

    for expected_seq, seq_dir in enumerate(entries, start=1):
        tag = f"{expected_seq:03d}"
        if seq_dir.name != tag or not inside_unlinked(seq_dir, base) or entry_problem(seq_dir, folder=True) or not seq_dir.is_dir():
            raise RuleBaselineError(f"unexpected or malformed rules-baseline entry: {seq_dir.name!r} (expected {tag})")
        rec_path = seq_dir / "record.json"
        if entry_problem(rec_path) or not rec_path.is_file():
            raise RuleBaselineError(f"rules-baseline/{tag}/record.json missing or unsafe")
        try:
            rec = read_json(rec_path)
        except (OSError, ValueError) as exc:
            raise RuleBaselineError(f"rules-baseline/{tag}/record.json unreadable: {exc}") from None
        if not isinstance(rec, dict) or rec.get("schema") != RULES_BASELINE_SCHEMA:
            raise RuleBaselineError(f"rules-baseline/{tag}/record.json has invalid schema")
        if rec.get("status") != "applied":
            raise RuleBaselineError(f"rules-baseline/{tag} status is {rec.get('status')!r}, not 'applied'")
        if type(rec.get("seq")) is not int or rec["seq"] != expected_seq or type(rec.get("prev_seq")) is not int or rec["prev_seq"] != expected_seq - 1:
            raise RuleBaselineError(f"rules-baseline/{tag} seq/prev_seq chain mismatch")
        if rec.get("run") != str(run.path) or rec.get("source_root") != source_root:
            raise RuleBaselineError(f"rules-baseline/{tag} belongs to another run or source root")
        acc = rec.get("accepted_count")
        if type(acc) is not int or not (prev_accepted <= acc <= accepted_len):
            raise RuleBaselineError(f"rules-baseline/{tag} accepted_count {acc!r} out of range [{prev_accepted}, {accepted_len}]")
        prev_accepted = acc
        files = rec.get("files")
        if not isinstance(files, dict) or set(files) != set(_RULE_ROLES):
            raise RuleBaselineError(f"rules-baseline/{tag} files map is malformed")

        expected_names = {"record.json"}
        after_map: dict[str, str | None] = {}
        changed_any = False
        for role in _RULE_ROLES:
            entry, allow_none = files[role], role == "dru"
            if not isinstance(entry, dict) or entry.get("rel") != rels[role]:
                raise RuleBaselineError(f"rules-baseline/{tag} {role} entry rel mismatch")
            before, after, w_before, w_after = (
                _sha(entry.get(k), f"{tag}.{role}.{k}", allow_none=allow_none) for k in _SHA_FIELDS
            )
            if before != prev_shas[role]:
                raise RuleBaselineError(f"rules-baseline/{tag} {role} before_sha256 breaks chain")
            if before != after:
                changed_any = True
                refreshed_roles.add(role)
                if w_before != before or w_after != after:
                    raise RuleBaselineError(f"rules-baseline/{tag} {role} work hash mismatch")
            elif w_after != w_before:
                raise RuleBaselineError(f"rules-baseline/{tag} unchanged {role} altered work hash")
            exp_snap = f"{name}.kicad_{role}" if after is not None else None
            if entry.get("snapshot") != exp_snap:
                raise RuleBaselineError(f"rules-baseline/{tag} {role} snapshot name mismatch")
            if exp_snap is not None:
                snap_path = seq_dir / exp_snap
                if entry_problem(snap_path) or not snap_path.is_file() or sha256_file(snap_path) != after:
                    raise RuleBaselineError(f"rules-baseline/{tag}/{exp_snap} missing, unsafe, or hash mismatch")
                expected_names.add(exp_snap)
            after_map[role] = after
        if not changed_any:
            raise RuleBaselineError(f"rules-baseline/{tag} records no rule file change")
        actual_names = {p.name for p in seq_dir.iterdir()}
        if actual_names != expected_names:
            raise RuleBaselineError(f"rules-baseline/{tag} has unexpected files: {sorted(actual_names ^ expected_names)}")
        cur_paths = {r: seq_dir / f"{name}.kicad_{r}" for r in _RULE_ROLES}
        expected_diff = rule_relaxations(prev_paths["pro"], prev_paths["dru"], cur_paths["pro"], cur_paths["dru"])
        if expected_diff["errors"] or rec.get("rule_diff") != expected_diff:
            raise RuleBaselineError(f"rules-baseline/{tag} rule_diff does not match verified snapshots")
        prev_shas, prev_paths = after_map, cur_paths
        records.append(rec)

    if verify_source:
        try:
            root = safe_path(Path(source_root), folder=True)
            live = {r: _hash(root / rel) for r, rel in rels.items()}
        except (OSError, ValueError) as exc:
            raise RuleBaselineError(f"cannot verify live source against rules-baseline: {exc}") from None
        if live != prev_shas:
            chained = post_refresh_applies(
                run, len(records), {rels[r]: prev_shas[r] for r in _RULE_ROLES}, pending=pending_apply)
            for r in _RULE_ROLES:
                if live[r] != prev_shas[r] and (
                    live[r] is None or not any(hit["sha256"] == live[r] for hit in chained.get(rels[r], []))
                ):
                    raise RuleSourceDrift(
                        rels[r], f"live source {rels[r]} does not match rules-baseline/{len(records):03d} "
                        "(reverted or modified without kai rules refresh)")

    return {
        "seq": len(records),
        "accepted_count": prev_accepted,
        "pro": prev_paths["pro"],
        "dru": prev_paths["dru"],
        "files": records[-1]["files"],
        "refreshed_rels": {
            records[-1]["files"][r]["rel"]: records[-1]["files"][r]["after_sha256"]
            for r in _RULE_ROLES if r in refreshed_roles
        },
        "records": records,
    }


def rule_baseline(run) -> tuple[Path, Path]:
    """Active rule judgment baseline (.kicad_pro, .kicad_dru): latest verified refresh, else original/."""
    state = load_rules_baseline(run)
    if state is not None:
        return state["pro"], state["dru"]
    pf = run.project_files("original")
    return pf["pro"], pf["pro"].with_suffix(".kicad_dru")


def refresh_rules(run) -> dict:
    """Read user-edited source .kicad_pro/.kicad_dru, snapshot into rules-baseline/<NNN>/, and update work/."""
    from .core import entry_problem, inside_unlinked, now, remove_file, remove_tree, sha256_file, write_bytes, write_json
    from .export import gate_integrity
    from .lifecycle import refuse_if_closing, run_lock
    from .project import source_root_problem
    from .source_apply import _hash, _locks, safe_path

    if run.kind != "project":
        raise ValueError(f"kai rules refresh needs a KiCad project; {run.path.name} is a library run")
    with run_lock(run.path, "kai rules refresh"):
        refuse_if_closing(run.path)
        if problem := source_root_problem(run.meta):
            raise ValueError(problem)
        root = safe_path(Path(run.meta["source_root"]), folder=True)
        name, rels = run.meta["project_name"], _rule_rels(run)
        src_paths = {r: safe_path(root / rel) for r, rel in rels.items()}
        work_paths = {r: safe_path(run.tree("work") / rel) for r, rel in rels.items()}
        for p in src_paths.values():
            _locks(run, p)

        prev = load_rules_baseline(run, verify_source=False)
        if prev is None:
            base_paths, _, base_shas = _original_rule_state(run)
            prev_seq, next_seq = 0, 1
        else:
            base_paths = {r: prev[r] for r in _RULE_ROLES}
            base_shas = {r: prev["files"][r]["after_sha256"] for r in _RULE_ROLES}
            prev_seq, next_seq = prev["seq"], prev["seq"] + 1

        if not src_paths["pro"].is_file():
            raise ValueError(f"source project file is missing (deleting .kicad_pro is refused): {src_paths['pro']}")
        if not work_paths["pro"].is_file():
            raise ValueError(f"work project file is missing: {work_paths['pro']}")

        # Single read of source bytes, hashed and parsed before any mutation.
        src = {r: _read_optional(src_paths[r]) for r in _RULE_ROLES}
        changed_roles = [r for r in _RULE_ROLES if src[r][1] != base_shas[r]]
        if not changed_roles:
            raise ValueError("source .kicad_pro and .kicad_dru match the active rule baseline; nothing to refresh")

        tmp_root = run.path / "tmp"
        if not inside_unlinked(tmp_root, run.path) or entry_problem(tmp_root, folder=True):
            raise ValueError(f"unsafe run tmp folder: {tmp_root}")
        tmp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="rules-refresh-", dir=tmp_root) as stage:
            stage_paths = {r: Path(stage) / f"{name}.kicad_{r}" for r in _RULE_ROLES}
            for r, (data, _) in src.items():
                if data is not None:
                    stage_paths[r].write_bytes(data)
            rule_diff = rule_relaxations(base_paths["pro"], base_paths["dru"], stage_paths["pro"], stage_paths["dru"])
        if rule_diff["errors"]:
            raise ValueError("cannot parse source rule files: " + "; ".join(rule_diff["errors"]))

        work = {r: _read_optional(work_paths[r]) for r in _RULE_ROLES}
        conflicts = [
            f"{rels[r]} differs in work/ vs baseline ({_conflict_summary(r, base_paths[r], work_paths[r])})"
            for r in changed_roles if work[r][1] != base_shas[r]
        ]
        if conflicts:
            raise ValueError("refusing to merge conflicting work/ changes: " + "; ".join(conflicts))

        gate_before = gate_integrity(run)
        base_dir = run.path / RULES_BASELINE_DIR
        if not inside_unlinked(base_dir, run.path) or entry_problem(base_dir, folder=True):
            raise ValueError(f"unsafe {RULES_BASELINE_DIR}/ folder")
        base_created = not base_dir.exists()
        seq_dir = base_dir / f"{next_seq:03d}"
        if os.path.lexists(seq_dir):
            raise ValueError(f"baseline folder already exists: {seq_dir}")

        replaced: list[tuple[Path, bytes | None]] = []
        try:
            seq_dir.mkdir(parents=True, exist_ok=False)
            snaps: dict[str, str | None] = {}
            for r in _RULE_ROLES:
                data, sha = src[r]
                if data is None:
                    snaps[r] = None
                    continue
                snap = seq_dir / f"{name}.kicad_{r}"
                write_bytes(snap, data)
                snap.chmod(snap.stat().st_mode & ~stat.S_IWRITE)
                if sha256_file(snap) != sha:
                    raise ValueError(f"rules-baseline .kicad_{r} snapshot hash mismatch")
                snaps[r] = snap.name

            for r in changed_roles:
                wp = work_paths[r]
                if _hash(wp) != work[r][1]:
                    raise ValueError(f"work .kicad_{r} changed before replacement")
                if src[r][0] is not None:
                    write_bytes(wp, src[r][0])
                elif os.path.lexists(wp):
                    remove_file(wp)
                replaced.append((wp, work[r][0]))

            for p in src_paths.values():
                _locks(run, p)
            if any(_hash(src_paths[r]) != src[r][1] for r in _RULE_ROLES):
                raise ValueError("source rule files changed during refresh")
            work_after = {r: _hash(work_paths[r]) for r in _RULE_ROLES}
            if any(work_after[r] != (src[r][1] if r in changed_roles else work[r][1]) for r in _RULE_ROLES):
                raise ValueError("work rule files changed during refresh")

            record = {
                "schema": RULES_BASELINE_SCHEMA,
                "seq": next_seq,
                "prev_seq": prev_seq,
                "at": now(),
                "run": str(run.path),
                "source_root": str(root),
                "accepted_count": len(run.meta.get("accepted") or []),
                "status": "applied",
                "files": {
                    r: {
                        "rel": rels[r],
                        "before_sha256": base_shas[r],
                        "work_before_sha256": work[r][1],
                        "after_sha256": src[r][1],
                        "snapshot": snaps[r],
                        "verified_work_after_sha256": work_after[r],
                    }
                    for r in _RULE_ROLES
                },
                "rule_diff": rule_diff,
            }
            write_json(seq_dir / "record.json", record)
        except BaseException as exc:
            undo_errors: list[str] = []
            for wp, old_bytes in reversed(replaced):
                try:
                    if old_bytes is None:
                        if os.path.lexists(wp):
                            remove_file(wp)
                    else:
                        write_bytes(wp, old_bytes)
                except BaseException as uexc:
                    undo_errors.append(f"{wp.name}: {uexc}")
            if not undo_errors:
                with contextlib.suppress(OSError, ValueError):
                    if os.path.lexists(seq_dir):
                        remove_tree(seq_dir, run.path)
                    if base_created and base_dir.is_dir() and not any(base_dir.iterdir()):
                        base_dir.rmdir()
            else:
                raise ValueError(f"{exc}; rollback also failed ({'; '.join(undo_errors)})") from exc
            raise

        changed_files = [rels[r] for r in changed_roles]
        gate_after = gate_integrity(run)
        if gate_after["invalidated"] and not gate_before["invalidated"] and isinstance(run.meta.get("gate"), dict):
            run.meta["gate"]["invalidated"] = {"at": now(), "reasons": gate_after["reasons"]}
            run.save()
        gate_notice = (
            "ERC settings changed: schematic gate PASS is now INVALIDATED; re-run `kai erc --force` and "
            "`kai gate --status PASS`"
            if gate_after["invalidated"] else None
        )
        run.journal("rules-refresh", seq=next_seq, changed=changed_files, accepted_count=record["accepted_count"],
                    relaxed=len(rule_diff["relaxed"]), gate_invalidated=bool(gate_after["invalidated"]))
        return {
            **record,
            "changed_files": changed_files,
            "record_path": str(seq_dir / "record.json"),
            "gate": {"status": gate_after["status"], "invalidated": gate_after["invalidated"],
                     "reasons": gate_after["reasons"], "notice": gate_notice},
        }


def cmd_rules_refresh(a) -> int:
    from .core import die, print_json
    from .run import Run

    run = Run.resolve(a.run)
    try:
        res = refresh_rules(run)
    except (OSError, ValueError) as exc:
        die(f"rules refresh refused: {exc}")
    print_json(res)
    return 0
