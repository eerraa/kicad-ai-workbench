"""Schematic-to-PCB synchronization (`kai pcb sync`): KIID_PATH-based diffing into a validated scratch edit.

Never mutates work/ directly. Validates and hashes the entire schematic hierarchy inside the selected tree,
exports KiCad's native S-expression netlist (`--format kicadsexpr`, preserving canonical escaped PCB net
names, sheetname/sheetfile, component classes, pin functions/types, and variants), resolves footprint
libraries via `library.FootprintResolver`, inspects `.kicad_mod` templates and board-wide prospective copper
contacts before mutation, and applies only the minimal diff through `pcb_build.build`.

Second consecutive sync produces zero operations and leaves the board untouched (idempotent).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import combinations
import math
import os
from pathlib import Path
import re
from typing import Any, Callable

from shapely.strtree import STRtree

from . import board as board_lib
from . import (core, edit, library, operation_context, pcb_build, pcb_connectivity, pcb_io, pcb_nc_lands, pcb_query,
               schematic)
from .kicad_backend import get_backend
from .pcb_contract import DELTA_SCHEMA, ContractError
from .run import Run, _sheet_refs

_RESERVED_FIELDS = frozenset(("Reference", "Value", "Footprint"))
_FLAG_KEYS = ("dnp", "exclude_from_bom", "exclude_from_pos_files", "board_only")
# The names KiCad reads, older formats included (`F&B.Cu`, `*In.Cu`, `Inner1.Cu`).
_COPPER_LAYER_RE = re.compile(r"^(?:\*(?:In)?|F|B|F&B|In(?:ner)?[1-9][0-9]*)\.Cu$")


@dataclass(frozen=True)
class SyncPlan:
    selector: str
    board: Path
    schematic: Path
    input_hashes: dict[str, str | None]
    delta: dict[str, Any]
    blockers: list[dict[str, Any]]
    warnings: list[str]
    to_instantiate: list[dict[str, Any]]
    to_update: list[dict[str, Any]]
    preserved_board_only: list[str]
    excluded_from_board: list[str]
    extra_board_footprints: list[str]
    matched_count: int
    schematic_hashes: dict[str, str] = field(default_factory=dict)
    tree_root: Path | None = None
    allow_missing_outline: bool = False
    kept_position_exclusions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SyncOutcome:
    ok: bool
    exit_code: int
    label: str
    selector: str
    dry_run: bool
    changed: bool
    idempotent: bool
    plan: SyncPlan
    build: pcb_build.Build | None = None
    parity: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)


def _allowance(timeout: float) -> float:
    if op := operation_context.current():
        return op.allowance(timeout)
    return timeout


def _schematic_hierarchy_hashes(sch: Path, tree_root: Path) -> tuple[dict[str, str], list[str]]:
    """Confine and SHA-256-hash the root schematic and every hierarchically referenced child sheet."""
    outside: list[str] = []
    hashes: dict[str, str] = {}
    if not sch.is_file():
        return hashes, [str(sch)]
    if not core.inside_unlinked(sch, tree_root):
        outside.append(str(sch))
        return hashes, outside
    rel_root = sch.relative_to(tree_root).as_posix()
    hashes[rel_root] = core.sha256_file(sch)
    for sheet in sorted(_sheet_refs(sch.parent, sch, set(), root=tree_root), key=lambda p: str(p)):
        if core.path_hazard(str(sheet)) or not core.inside_unlinked(sheet, tree_root) or not sheet.is_file():
            outside.append(str(sheet))
            continue
        hashes[sheet.relative_to(tree_root).as_posix()] = core.sha256_file(sheet)
    return hashes, outside


def _parse_board_sync_sexpr(board_path: Path) -> dict[str, Any]:
    """Read `net_tie_pad_groups`, static `component_classes`, and board `variants` from the `.kicad_pcb`."""
    out: dict[str, Any] = {"net_tie_groups": {}, "component_classes": {}, "variants": []}
    try:
        text = board_path.read_text(encoding="utf-8", errors="replace")
        root, _ = library.parse_sexpr(text)
    except (OSError, library.SexprError):
        return out
    variants: set[str] = set()
    for vblock in library._children(root, "variants"):
        for entry in vblock[1:]:
            if isinstance(entry, list) and entry:
                if len(entry) > 1 and isinstance(entry[1], str) and entry[1].strip():
                    variants.add(entry[1].strip())
            elif isinstance(entry, str) and entry.strip():
                variants.add(entry.strip())
    for fp in library._children(root, "footprint"):
        uuids = library._children(fp, "uuid")
        if not uuids or len(uuids[0]) < 2 or not isinstance(uuids[0][1], str):
            continue
        fp_uid = uuids[0][1].lower()
        groups: list[set[str]] = []
        for form in library._children(fp, "net_tie_pad_groups"):
            for entry in form[1:]:
                if isinstance(entry, str):
                    members = {tok.strip() for tok in entry.split(",") if tok.strip()}
                    if members:
                        groups.append(members)
        if groups:
            out["net_tie_groups"][fp_uid] = groups
        classes: set[str] = set()
        for cc_form in library._children(fp, "component_classes"):
            for cls_form in library._children(cc_form, "class"):
                if len(cls_form) > 1 and isinstance(cls_form[1], str) and cls_form[1].strip():
                    classes.add(cls_form[1].strip())
        if classes:
            out["component_classes"][fp_uid] = sorted(classes)
        for vform in library._children(fp, "variant"):
            if len(vform) > 1 and isinstance(vform[1], str) and vform[1].strip():
                variants.add(vform[1].strip())
    out["variants"] = sorted(variants)
    return out


def _parse_net_tie_groups(board_path: Path) -> dict[str, list[set[str]]]:
    """Compatibility helper returning {fp_uuid_lower: [set(pad_nums), ...]}."""
    return _parse_board_sync_sexpr(board_path)["net_tie_groups"]


def _inspect_footprint_template(mod_path: Path) -> dict[str, Any]:
    """Inspect a `.kicad_mod` template for copper pad counts, Edge.Cuts graphics, net_tie_pad_groups and its
    position-file attribute."""
    text = mod_path.read_text(encoding="utf-8", errors="replace")
    root, _ = library.parse_sexpr(text)
    copper_pad_counts: Counter = Counter()
    has_edge_cuts = False
    net_tie_groups: list[set[str]] = []
    for form in library._children(root, "net_tie_pad_groups"):
        for entry in form[1:]:
            if isinstance(entry, str):
                members = {tok.strip() for tok in entry.split(",") if tok.strip()}
                if members:
                    net_tie_groups.append(members)
    for child in root[1:]:
        if not isinstance(child, list) or not child:
            continue
        head = child[0]
        if head == "pad" and len(child) >= 2 and isinstance(child[1], str):
            pad_num = child[1]
            layers_forms = library._children(child, "layers")
            pad_layers = [tok for form in layers_forms for tok in form[1:] if isinstance(tok, str)]
            # KiCad drops the number of a pad without plating.
            if "np_thru_hole" not in child[2:3] and any(_COPPER_LAYER_RE.fullmatch(layer) for layer in pad_layers):
                copper_pad_counts[pad_num] += 1
        else:
            for layer_form in library._children(child, "layer"):
                if len(layer_form) > 1 and layer_form[1] == "Edge.Cuts":
                    has_edge_cuts = True
    return {
        "copper_pad_counts": dict(copper_pad_counts),
        "has_edge_cuts": has_edge_cuts,
        "net_tie_groups": net_tie_groups,
        # KiCad 5 wrote `virtual`, which KiCad 10 reads as excluded from position files and from the BOM.
        "exclude_from_pos_files": any(token in form for form in library._children(root, "attr")
                                      for token in ("exclude_from_pos_files", "virtual")),
    }


def _board_bbox(geometry: dict[str, Any]) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    for poly in geometry.get("outline", []):
        for x, y in poly.get("outer", []):
            xs.append(float(x))
            ys.append(float(y))
    if not xs or not ys:
        return (0.0, 0.0, 100.0, 100.0)
    return (min(xs), min(ys), max(xs), max(ys))


def _occupied_footprint_boxes(geometry: dict[str, Any]) -> list[tuple[float, float, float, float]]:
    """Bounding boxes (with 2 mm clearance padding) of all existing footprints on the board."""
    pad_by_fp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pad in geometry.get("pads", []):
        pad_by_fp[(pad.get("footprint") or "").lower()].append(pad)
    boxes: list[tuple[float, float, float, float]] = []
    for fp in geometry.get("footprints", []):
        xs = [float(fp["pos"][0])]
        ys = [float(fp["pos"][1])]
        for polys in (fp.get("courtyards") or {}).values():
            for poly in polys:
                for x, y in poly.get("outer", []):
                    xs.append(float(x))
                    ys.append(float(y))
        for pad in pad_by_fp.get(fp["id"].lower(), ()):
            xs.append(float(pad["pos"][0]))
            ys.append(float(pad["pos"][1]))
            for polys in (pad.get("copper") or {}).values():
                for poly in polys:
                    for x, y in poly.get("outer", []):
                        xs.append(float(x))
                        ys.append(float(y))
        boxes.append((min(xs) - 2.0, min(ys) - 2.0, max(xs) + 2.0, max(ys) + 2.0))
    return boxes


def _snap_half_mm(val: float) -> float:
    return round(round(val * 2.0) / 2.0, 3)


def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def _placement_positions(geometry: dict[str, Any], count: int) -> list[list[float]]:
    """Allocate deterministic off-board staging slots skipping occupied existing footprint extents."""
    if count <= 0:
        return []
    _min_x, min_y, max_x, _max_y = _board_bbox(geometry)
    occupied = _occupied_footprint_boxes(geometry)
    start_x = _snap_half_mm(max_x + 10.0)
    start_y = _snap_half_mm(min_y)
    positions: list[list[float]] = []
    slot = 0
    while len(positions) < count:
        col = slot // 10
        row = slot % 10
        slot += 1
        x = _snap_half_mm(start_x + col * 15.0)
        y = _snap_half_mm(start_y + row * 8.0)
        cand_box = (x - 3.0, y - 3.0, x + 3.0, y + 3.0)
        if any(_boxes_overlap(cand_box, occ) for occ in occupied):
            continue
        positions.append([x, y])
        occupied.append(cand_box)
    return positions


def _routed_pad_map(geometry: dict[str, Any]) -> dict[str, dict[str, list[str]]]:
    """Return {pad_id_lower: {"tracks": [...], "vias": [...]}} for every copper pad attached to tracks/vias.

    Fails closed (raises BuildError) if `pcb_connectivity` does not complete, so indirect routed-pad
    protection can never silently vanish on timeout or budget overflow.
    """
    tolerance = float(geometry["provenance"]["tolerance"])
    join = 2.0 * tolerance
    budgets = pcb_query.Budgets(timeout_s=120.0)
    routed: dict[str, dict[str, set[str]]] = defaultdict(lambda: {"tracks": set(), "vias": set()})

    # If the board has no outline (initial sync on a blank board), connectivity only needs copper kinds,
    # so pass a shallow copy with empty unsupported when only outline is missing.
    conn_geom = geometry
    if geometry.get("unsupported") and all(u.get("kind") == "outline" for u in geometry["unsupported"]):
        conn_geom = {**geometry, "unsupported": []}
    conn = pcb_connectivity.connectivity(conn_geom, fills="saved", zone_fills=False, budgets=budgets)
    if not conn.get("ok") or not conn.get("data"):
        reasons = "; ".join(f"{e.get('path')}: {e.get('reason')}" for e in conn.get("errors", []))
        raise pcb_build.BuildError(
            "/connectivity",
            f"connectivity analysis incomplete ({conn.get('completeness')}): {reasons or 'cannot verify routed pads'}",
        )
    for net_info in conn["data"]["nets"].values():
        for comp in net_info["components"]:
            tracks = comp.get("tracks") or []
            vias = comp.get("vias") or []
            if not tracks and not vias:
                continue
            for pad in comp.get("pads") or []:
                pid = pad["id"].lower()
                routed[pid]["tracks"].update(tracks)
                routed[pid]["vias"].update(vias)

    # Geometric intersection against all tracks and vias per copper layer (covers cross-net touching too).
    copper_by_layer: dict[str, list[tuple[str, str, Any]]] = defaultdict(list)
    for track in geometry.get("tracks", []):
        geom = pcb_query.stroke(track, tolerance, budgets)
        copper_by_layer[track["layer"]].append(("tracks", track["id"], geom))
    for via in geometry.get("vias", []):
        for layer, polys in (via.get("copper") or {}).items():
            for poly in pcb_query.polygons(polys):
                copper_by_layer[layer].append(("vias", via["id"], poly))

    trees: dict[str, tuple[STRtree, list[tuple[str, str, Any]]]] = {}
    for layer, items in copper_by_layer.items():
        trees[layer] = (STRtree([entry[2] for entry in items]), items)

    for pad in geometry.get("pads", []):
        pid = pad["id"].lower()
        for layer, polys in (pad.get("copper") or {}).items():
            if layer not in trees or not polys:
                continue
            tree, items = trees[layer]
            for pgeom in pcb_query.polygons(polys):
                for hit_idx in tree.query(pgeom, predicate="dwithin", distance=join).tolist():
                    kind, uid, _ = items[hit_idx]
                    routed[pid][kind].add(uid)

    return {
        pid: {"tracks": sorted(info["tracks"]), "vias": sorted(info["vias"])}
        for pid, info in routed.items()
        if info["tracks"] or info["vias"]
    }


def _board_prospective_pad_shorts(
    board_fps: list[dict[str, Any]],
    geom_pads: dict[str, dict[str, Any]],
    target_net_by_pad: dict[str, str],
    changed_pad_ids: set[str],
    net_tie_groups: dict[str, list[set[str]]],
    tolerance: float,
    told_apart: set[frozenset[str]],
) -> list[dict[str, Any]]:
    """Board-wide prospective pad-to-pad contact check after proposed pad_net updates.

    Checks both same-footprint AND cross-footprint copper pad overlaps on every copper layer.
    Exempts ONLY pad pairs of one footprint
    - whose pad numbers both appear in one explicitly declared `(net_tie_pad_groups ...)` group of that footprint,
    - of one number with two NC nets, which KiCad's DRC accepts,
    - `told_apart`: too close to judge, and the nets they already have say that they do not touch (pcb_nc_lands).
    """
    if not changed_pad_ids:
        return []
    join = 2.0 * tolerance
    by_layer: dict[str, list[tuple[str, str, str, str, str, Any]]] = defaultdict(list)
    for fp in board_fps:
        fp_uid = fp["id"].lower()
        fp_ref = fp["ref"]
        for pad in fp.get("pads", []):
            puid = pad["id"].lower()
            gpad = geom_pads.get(puid)
            if not gpad:
                continue
            tnet = target_net_by_pad.get(puid, pad["net"])
            for layer, polys in (gpad.get("copper") or {}).items():
                for poly in pcb_query.polygons(polys):
                    by_layer[layer].append((fp_uid, fp_ref, pad["id"], pad["number"], tnet, poly))

    def _exempt(fp_a: str, num_a: str, net_a: str, fp_b: str, num_b: str, net_b: str) -> bool:
        if fp_a != fp_b:
            return False
        if num_a == num_b and net_a.startswith("unconnected-") and net_b.startswith("unconnected-"):
            return True
        return any(num_a in grp and num_b in grp for grp in net_tie_groups.get(fp_a, ()))

    conflicts: list[dict[str, Any]] = []
    seen_pairs: set[frozenset[str]] = set()
    for layer, entries in by_layer.items():
        if len(entries) < 2:
            continue
        tree = STRtree([e[5] for e in entries])
        for i, (fp_a, ref_a, id_a, num_a, net_a, poly_a) in enumerate(entries):
            for j in tree.query(poly_a, predicate="dwithin", distance=join).tolist():
                if j <= i:
                    continue
                fp_b, ref_b, id_b, num_b, net_b, _ = entries[j]
                if id_a.lower() == id_b.lower():
                    continue
                if id_a.lower() not in changed_pad_ids and id_b.lower() not in changed_pad_ids:
                    continue
                if net_a == net_b or (not net_a and not net_b):
                    continue
                pair = frozenset((id_a.lower(), id_b.lower()))
                if pair in told_apart or _exempt(fp_a, num_a, net_a, fp_b, num_b, net_b):
                    continue
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                conflicts.append({
                    "layer": layer,
                    "cross_footprint": fp_a != fp_b,
                    "pads": [
                        {"ref": ref_a, "id": id_a, "number": num_a, "target_net": net_a},
                        {"ref": ref_b, "id": id_b, "number": num_b, "target_net": net_b},
                    ],
                })
    return conflicts


def _desired_fields(comp: dict[str, Any]) -> dict[str, str]:
    fields = {k: v for k, v in (comp.get("fields") or {}).items() if k not in _RESERVED_FIELDS}
    # KiCad 10 exports Datasheet "" even when schematic had "~", matching DRC parity.
    if "Datasheet" not in fields:
        ds = comp.get("datasheet") or ""
        fields["Datasheet"] = "" if ds == "~" else ds
    return fields


def _desired_flags(comp: dict[str, Any], *, exclude_from_pos_files: bool) -> dict[str, bool]:
    """KiCad's parity check compares DNP and the BOM exclusion in both directions, but never position files: where the
    schematic is silent, `exclude_from_pos_files` (the board's or the template's own setting) stands."""
    stated = comp.get("exclude_from_pos_files")
    return {
        "dnp": bool(comp.get("dnp")),
        "exclude_from_bom": bool(comp.get("exclude_from_bom")),
        "exclude_from_pos_files": bool(exclude_from_pos_files if stated is None else stated),
        "board_only": False,
    }


def _desired_sheet_meta(comp: dict[str, Any]) -> tuple[str, str]:
    sheetname = comp.get("sheetname")
    if sheetname is None:
        sheetname = (comp.get("sheetpath") or {}).get("names") or ""
    sheetfile = comp.get("sheetfile")
    if sheetfile is None:
        sheetfile = (comp.get("properties") or {}).get("Sheetfile") or ""
    return str(sheetname), str(sheetfile)


def _resolve_sync_files(run: Run, label: str | None, *, continue_edit: bool) -> tuple[str, Path, Path, Path, Path, Path]:
    if run.kind != "project":
        raise pcb_io.PCBIOError("/run", "PCB commands require a project run")
    if continue_edit:
        if not label:
            raise ContractError("/label", "--continue requires an edit label")
        pcb_io._label(label)
        root = edit._edit_root(run, label)
        edit._refuse_applied(run, label)
        marker = core.read_json(root / edit.EDIT_MARKER)
        if not marker:
            core.die(f"no prepared edit copy at {root} (kai edit {run.path.name} {label} --prepare)")
        rels = run.meta["copied_dirs"]
        stale = edit._work_changes_since_prepare(
            marker["base_sha256"], edit.tree_hashes(edit.tree_files(run.tree("work"), rels)))
        if stale:
            core.die(f"work/ changed since this copy was prepared {stale}; " + edit._stale_hint(run, label))
        proj_dir = root / run.meta["project_rel_dir"]
        name = run.meta["project_name"]
        sch = proj_dir / f"{name}.kicad_sch"
        pcb = pcb_io.resolve_board(run, f"edit:{label}")
        pro = proj_dir / f"{name}.kicad_pro"
        return f"edit:{label}", root, proj_dir, sch, pcb, pro
    pf = run.project_files("work")
    pcb = pcb_io.resolve_board(run, "work")
    return "work", run.tree("work"), pf["pcb"].parent, pf["sch"], pcb, pf["pro"]


def _export_fresh_netlist(sch: Path, temp: Path, timeout: float) -> dict[str, Any]:
    if not sch.is_file():
        raise pcb_io.PCBIOError("/schematic", f"schematic not found: {sch}")
    sexpr_path = temp / "sync-netlist.net"
    rc, _out, err, _secs = core.run_cmd(
        [core.KICAD_CLI, "sch", "export", "netlist", "--format", "kicadsexpr", "--output", sexpr_path, sch],
        cwd=temp, timeout=_allowance(timeout), log=temp / "netlist.log",
    )
    if rc != 0 or not sexpr_path.is_file():
        raise pcb_build.BuildError("/netlist", f"kicad-cli netlist export failed (rc={rc}): {err.strip()[:400]}")
    nl = schematic.parse_sexpr_netlist(sexpr_path)
    # KiCad's kicadsexpr netlist omits exclude_from_board components; also export kicadxml to report them.
    xml_path = temp / "sync-netlist.xml"
    rc_xml, _out_x, _err_x, _ = core.run_cmd(
        [core.KICAD_CLI, "sch", "export", "netlist", "--format", "kicadxml", "--output", xml_path, sch],
        cwd=temp, timeout=_allowance(timeout), log=temp / "netlist-xml.log",
    )
    if rc_xml == 0 and xml_path.is_file():
        xml_nl = schematic.parse_netlist(xml_path)
        seen_refs = {c["ref"] for c in nl["components"]}
        for comp in xml_nl.get("components", []):
            if comp.get("exclude_from_board") and comp["ref"] not in seen_refs:
                nl["components"].append(comp)
                seen_refs.add(comp["ref"])
    return nl


def _evaluate_alias_candidates(
    source_board: Path,
    temp: Path,
    *,
    nl: dict[str, Any],
    sync_meta: dict[str, Any],
    board_net_tie_groups: dict[str, list[set[str]]],
    resolver: library.FootprintResolver,
    timeout: float,
) -> dict[str, dict[str, Any]]:
    """Resolve and verify placed-equivalent FPID alias candidates in KiCad before planning."""
    board_by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fp in sync_meta.get("footprints", []):
        fpath = (fp.get("path") or "").strip().lower()
        if fpath and fpath != "/":
            board_by_path[fpath].append(fp)

    def _norm_ties(groups: list[set[str]]) -> list[tuple[str, ...]]:
        return sorted(tuple(sorted(g)) for g in groups if g)

    results: dict[str, dict[str, Any]] = {}
    kicad_candidates: list[dict[str, Any]] = []
    meta_by_uid: dict[str, dict[str, Any]] = {}

    for comp in sorted(nl.get("components", []), key=lambda c: ((c.get("kiid_path") or "").lower(), c.get("ref") or "")):
        if comp.get("exclude_from_board"):
            continue
        comp_paths = [p.lower() for p in (comp.get("kiid_paths") or []) if p]
        if not comp_paths:
            continue
        cands_by_id: dict[str, dict[str, Any]] = {}
        for p in comp_paths:
            for fp in board_by_path.get(p, ()):
                cands_by_id[fp["id"].lower()] = fp
        if len(cands_by_id) != 1:
            continue
        fp = next(iter(cands_by_id.values()))
        if fp.get("board_only") or fp["ref"] != comp["ref"]:
            continue
        target_fpid = (comp.get("footprint") or "").strip()
        if not target_fpid or fp["fpid"] == target_fpid:
            continue
        uid = fp["id"].lower()
        if fp.get("locked"):
            results[uid] = {"equivalent": False, "reasons": ["footprint_locked"]}
            continue
        resolved = resolver.resolve(target_fpid, include_hash=True)
        if resolved["status"] != "resolved":
            results[uid] = {"equivalent": False, "reasons": [f"template_{resolved['status']}"]}
            continue
        try:
            tpl_info = _inspect_footprint_template(Path(resolved["mod_path"]))
        except (OSError, library.SexprError):
            results[uid] = {"equivalent": False, "reasons": ["unreadable_footprint_template"]}
            continue
        if tpl_info["has_edge_cuts"]:
            results[uid] = {"equivalent": False, "reasons": ["footprint_outline_modification"]}
            continue
        if _norm_ties(board_net_tie_groups.get(uid, [])) != _norm_ties(tpl_info.get("net_tie_groups", [])):
            results[uid] = {"equivalent": False, "reasons": ["net_tie_mismatch"]}
            continue
        meta_by_uid[uid] = {"mod_sha256": resolved["mod_sha256"], "target_fpid": target_fpid}
        kicad_candidates.append({
            "id": fp["id"],
            "ref": fp["ref"],
            "from_fpid": fp["fpid"],
            "target_fpid": target_fpid,
            "pretty_dir": resolved["pretty_dir"],
            "fp_name": resolved["fp_name"],
            "mod_sha256": resolved["mod_sha256"],
        })

    if kicad_candidates:
        spec_path = temp / "fp-alias-spec.json"
        out_path = temp / "fp-alias-out.json"
        core.write_json(spec_path, {"candidates": kicad_candidates})
        res = get_backend().check_footprint_aliases(source_board, spec_path, out_path, timeout=_allowance(timeout))
        pcb_build._check_backend(res, "check-fp-aliases", temp / "check-fp-aliases.log")
        payload = core.read_json(out_path) or {}
        for item in payload.get("results", []):
            uid = item["id"].lower()
            extra = meta_by_uid.get(uid, {})
            results[uid] = {
                "equivalent": bool(item.get("equivalent")),
                "reasons": list(item.get("reasons") or []),
                **extra,
            }
    return results


def plan_sync(run: Run, *, label: str | None = None, continue_edit: bool = False,
              allow_alias_fpid: bool = False, timeout: float = 600.0) -> SyncPlan:
    """Compute a deterministic, preflight-checked sync plan without modifying work/ or scratch/edit/."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < math.inf:
        raise ContractError("/timeout", "expected finite positive seconds")
    selector, tree_root, proj_dir, sch, pcb, pro = _resolve_sync_files(run, label, continue_edit=continue_edit)
    hashes = pcb_io.input_hashes(run, pcb)
    sch_hashes, outside_sheets = _schematic_hierarchy_hashes(sch, tree_root)
    if outside_sheets:
        empty_delta = {"schema": DELTA_SCHEMA, "input_hashes": hashes, "new_nets": [], "operations": []}
        return SyncPlan(
            selector=selector, board=pcb, schematic=sch, input_hashes=hashes, delta=empty_delta,
            blockers=[{
                "kind": "schematic_outside_tree",
                "paths": outside_sheets,
                "reason": (f"schematic hierarchy references missing, linked, or outside-tree sheet(s): "
                           f"{outside_sheets}"),
            }],
            warnings=[], to_instantiate=[], to_update=[], preserved_board_only=[],
            excluded_from_board=[], extra_board_footprints=[], matched_count=0,
            schematic_hashes=sch_hashes, tree_root=tree_root,
        )

    fp_resolver = library.FootprintResolver(proj_dir, pro if pro.is_file() else None)
    alias_checks: dict[str, dict[str, Any]] = {}
    temp = pcb_io.allocate_temp(run, "pcb-sync")
    try:
        nl = _export_fresh_netlist(sch, temp, timeout)
        source_board, _source_path, geometry = pcb_build.extract_source(
            run, pcb, hashes, temp, timeout, fills="saved", allow_missing_outline=True)
        meta_path = temp / "sync-meta.json"
        res = get_backend().sync_meta(source_board, meta_path, timeout=_allowance(timeout))
        pcb_build._check_backend(res, "sync-meta", temp / "sync-meta.log")
        sync_meta = core.read_json(meta_path)
        board_sexpr = _parse_board_sync_sexpr(source_board)
        routed_pads = _routed_pad_map(geometry)
        if allow_alias_fpid:
            alias_checks = _evaluate_alias_candidates(
                source_board, temp, nl=nl, sync_meta=sync_meta,
                board_net_tie_groups=board_sexpr["net_tie_groups"], resolver=fp_resolver, timeout=timeout,
            )
        return _compute_plan(
            selector=selector,
            proj_dir=proj_dir,
            pro_path=pro if pro.is_file() else None,
            sch=sch,
            pcb=pcb,
            hashes=hashes,
            nl=nl,
            geometry=geometry,
            sync_meta=sync_meta,
            net_tie_groups=board_sexpr["net_tie_groups"],
            routed_pads=routed_pads,
            resolver=fp_resolver,
            board_component_classes=board_sexpr["component_classes"],
            board_variants=board_sexpr["variants"],
            schematic_hashes=sch_hashes,
            tree_root=tree_root,
            allow_missing_outline=bool(
                geometry.get("unsupported") and all(u.get("kind") == "outline" for u in geometry["unsupported"])),
            allow_alias_fpid=allow_alias_fpid,
            alias_checks=alias_checks,
            template_pads=lambda templates: _load_template_pads(
                source_board, temp, templates, float(geometry["provenance"]["tolerance"]), timeout),
        )
    finally:
        if os.path.lexists(temp):
            try:
                core.remove_tree(temp, run.path)
            except Exception:
                pass


def _load_template_pads(source_board: Path, temp: Path, templates: list[dict[str, Any]], tolerance: float,
                        timeout: float) -> dict[str, list[dict[str, Any]]]:
    """{template SHA-256: its canonical pads in the order of the file}, extracted by KiCad with the board's layers."""
    spec_path, out_path = temp / "template-pads-spec.json", temp / "template-pads.json"
    core.write_json(spec_path, {"tolerance": tolerance, "templates": [
        {key: t[key] for key in ("pretty_dir", "fp_name", "mod_sha256")} for t in templates]})
    log = temp / "template-pads.log"
    res = get_backend().template_pads(source_board, spec_path, out_path, timeout=_allowance(timeout), log=log)
    pcb_build._check_backend(res, "template-pads", log)
    return core.read_json(out_path)["pads"]


def _pins(pads: list[dict[str, Any]]) -> str:
    return "/".join(sorted({p["number"] for p in pads}))


def _undecided_land(ref: str, pin: str, base: str, pairs: list[dict[str, Any]], tolerance: float, remedy: str,
                    **where: Any) -> dict[str, Any]:
    return {
        "kind": "nc_land_undecided",
        "ref": ref,
        **where,
        "pad_number": pin,
        "net": base,
        "pairs": pairs,
        "reason": (f"cannot tell whether pads of unused pin {ref}.{pin} touch: {pairs[0]['gap_mm']} mm apart on "
                   f"{pairs[0]['layer']}, extracted to {tolerance} mm"
                   + (f", and {len(pairs) - 1} more in `pairs`" if len(pairs) > 1 else "")
                   + f". One land needs one net, separate lands need their own. {remedy}"),
    }


def _compute_plan(*, selector: str, proj_dir: Path, pro_path: Path | None, sch: Path, pcb: Path,
                  hashes: dict[str, str | None], nl: dict[str, Any], geometry: dict[str, Any],
                  sync_meta: dict[str, Any], net_tie_groups: dict[str, list[set[str]]],
                  routed_pads: dict[str, dict[str, list[str]]],
                  resolver: library.FootprintResolver | None = None,
                  board_component_classes: dict[str, list[str]] | None = None,
                  board_variants: list[str] | None = None,
                  schematic_hashes: dict[str, str] | None = None,
                  tree_root: Path | None = None,
                  allow_missing_outline: bool = False,
                  allow_alias_fpid: bool = False,
                  alias_checks: dict[str, dict[str, Any]] | None = None,
                  template_pads: Callable[[list[dict[str, Any]]], dict[str, list[dict[str, Any]]]] | None = None,
                  ) -> SyncPlan:
    blockers: list[dict[str, Any]] = []
    warnings: list[str] = []
    board_classes = board_component_classes or {}

    # 0. Refuse unsupported schematic or board variants rather than silently claiming idempotency.
    all_variants = sorted(set(nl.get("variants") or []) | set(board_variants or []))
    if all_variants:
        blockers.append({
            "kind": "unsupported_component_variants",
            "variants": all_variants,
            "reason": (f"schematic/board defines component variants {all_variants}; "
                       "variant synchronization is not supported in v1"),
        })

    all_comps = nl.get("components", [])
    excluded_from_board = sorted(c["ref"] for c in all_comps if c.get("exclude_from_board"))
    active_comps = [c for c in all_comps if not c.get("exclude_from_board")]

    # 1. Validate unique schematic references (netlist <node ref=...> keys pins by ref).
    ref_counts = Counter(c.get("ref") or "" for c in active_comps)
    for ref, count in sorted(ref_counts.items()):
        if not ref or count > 1:
            blockers.append({
                "kind": "duplicate_schematic_reference",
                "ref": ref,
                "count": count,
                "reason": (f"schematic has {count} components with reference {ref!r}; "
                           "annotate unique references before syncing"),
            })

    # 2. Build (ref -> pin -> net) and (ref -> pin -> {function, type}) from netlist; refuse conflicts.
    pin_nets: dict[str, dict[str, str]] = defaultdict(dict)
    pin_meta: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
    for net_rec in nl.get("nets", []):
        net_name = net_rec.get("name") or ""
        for node in net_rec.get("nodes", []):
            ref = node.get("ref") or ""
            pin = node.get("pin") or ""
            if not ref or not pin:
                continue
            existing = pin_nets[ref].get(pin)
            if existing is not None and existing != net_name:
                blockers.append({
                    "kind": "ambiguous_pin_net",
                    "ref": ref,
                    "pin": pin,
                    "nets": sorted({existing, net_name}),
                    "reason": f"netlist assigns pin {ref}.{pin} to multiple nets: {existing!r}, {net_name!r}",
                })
            else:
                pin_nets[ref][pin] = net_name
                pin_meta[ref][pin] = {
                    "function": node.get("function") or "",
                    "type": node.get("type") or "",
                }

    # 3. Validate schematic KIID_PATH uniqueness and presence.
    sch_path_owners: dict[str, list[str]] = defaultdict(list)
    for comp in active_comps:
        paths = [p.lower() for p in (comp.get("kiid_paths") or []) if p]
        if not paths or not comp.get("kiid_path"):
            blockers.append({
                "kind": "missing_kiid_path",
                "ref": comp.get("ref") or "",
                "reason": f"component {comp.get('ref')!r} has no KIID_PATH (tstamps) in exported netlist",
            })
            continue
        for p in set(paths):
            sch_path_owners[p].append(comp.get("ref") or "")
    for p, owners in sorted(sch_path_owners.items()):
        if len(owners) > 1:
            blockers.append({
                "kind": "ambiguous_schematic_kiid_path",
                "path": p,
                "refs": sorted(owners),
                "reason": f"multiple schematic components share KIID_PATH {p!r}: {sorted(owners)}",
            })

    # 4. Index board footprints by KIID_PATH and reference; detect ambiguous board KIID_PATHs.
    board_fps = sync_meta.get("footprints", [])
    board_by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
    board_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fp in board_fps:
        board_by_ref[fp["ref"]].append(fp)
        fpath = (fp.get("path") or "").strip().lower()
        if fpath and fpath != "/":
            board_by_path[fpath].append(fp)
    for fpath, fps in sorted(board_by_path.items()):
        if len(fps) > 1:
            blockers.append({
                "kind": "ambiguous_board_kiid_path",
                "path": fpath,
                "refs": sorted(f["ref"] for f in fps),
                "ids": sorted(f["id"] for f in fps),
                "reason": f"multiple board footprints share KIID_PATH {fpath!r}: {sorted(f['ref'] for f in fps)}",
            })

    geom_pads = {p["id"].lower(): p for p in geometry.get("pads", [])}
    tolerance = float(geometry["provenance"]["tolerance"])
    fp_resolver = resolver if resolver is not None else library.FootprintResolver(proj_dir, pro_path)

    matched_board_ids: set[str] = set()
    to_instantiate: list[dict[str, Any]] = []
    to_update_entries: list[tuple[dict[str, Any], dict[str, Any]]] = []
    new_comp_entries: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    approved_alias_fpids: dict[str, dict[str, str]] = {}
    alias_map = alias_checks or {}

    # 5. Match schematic components strictly by KIID_PATH (supporting multi-unit kiid_paths set).
    for comp in sorted(active_comps, key=lambda c: ((c.get("kiid_path") or "").lower(), c.get("ref") or "")):
        comp_paths = [p.lower() for p in (comp.get("kiid_paths") or []) if p]
        if not comp_paths:
            continue
        candidates_by_id: dict[str, dict[str, Any]] = {}
        for p in comp_paths:
            for fp in board_by_path.get(p, ()):
                candidates_by_id[fp["id"].lower()] = fp
        if len(candidates_by_id) > 1:
            blockers.append({
                "kind": "ambiguous_instance_match",
                "ref": comp["ref"],
                "kiid_paths": comp["kiid_paths"],
                "board_ids": sorted(fp["id"] for fp in candidates_by_id.values()),
                "reason": f"component {comp['ref']} matches multiple board footprints by KIID_PATH",
            })
            continue
        if len(candidates_by_id) == 1:
            fp = next(iter(candidates_by_id.values()))
            matched_board_ids.add(fp["id"].lower())
            if fp.get("board_only"):
                blockers.append({
                    "kind": "board_only_path_collision",
                    "ref": comp["ref"],
                    "board_ref": fp["ref"],
                    "id": fp["id"],
                    "path": fp["path"],
                    "reason": (f"board footprint {fp['ref']!r} ({fp['id']}) is marked board_only=True yet shares "
                               f"KIID_PATH {fp['path']!r} with schematic {comp['ref']!r}; refusing to overwrite"),
                })
                continue
            if fp["ref"] != comp["ref"]:
                blockers.append({
                    "kind": "reference_mismatch",
                    "ref": comp["ref"],
                    "board_ref": fp["ref"],
                    "id": fp["id"],
                    "path": fp["path"],
                    "reason": (f"board footprint {fp['ref']!r} ({fp['id']}) matches KIID_PATH {fp['path']!r} "
                               f"of schematic {comp['ref']!r}; align references before sync"),
                })
                continue
            if comp["footprint"] and fp["fpid"] != comp["footprint"]:
                acheck = alias_map.get(fp["id"].lower()) if allow_alias_fpid else None
                if (allow_alias_fpid and acheck is not None and acheck.get("equivalent") is True
                        and acheck.get("mod_sha256") and acheck.get("target_fpid") == comp["footprint"]):
                    approved_alias_fpids[fp["id"].lower()] = {
                        "from_fpid": fp["fpid"],
                        "fpid": comp["footprint"],
                        "mod_sha256": acheck["mod_sha256"],
                    }
                else:
                    blocker: dict[str, Any] = {
                        "kind": "footprint_replacement_deferred",
                        "ref": comp["ref"],
                        "id": fp["id"],
                        "board_fpid": fp["fpid"],
                        "schematic_fpid": comp["footprint"],
                    }
                    if allow_alias_fpid:
                        reasons = list((acheck or {}).get("reasons") or ["alias_equivalence_not_verified"])
                        blocker["alias_mismatch_reasons"] = reasons
                        blocker["reason"] = (
                            f"footprint replacement for {comp['ref']} ({fp['fpid']} -> {comp['footprint']}) "
                            f"failed proven-alias equivalence check ({', '.join(reasons)}); "
                            "replace physically differing footprints in KiCad or a separate edit"
                        )
                    else:
                        blocker["reason"] = (
                            f"footprint replacement for {comp['ref']} ({fp['fpid']} -> {comp['footprint']}) "
                            "is deferred past v1; pass --allow-alias-fpid for proven-equivalent library aliases "
                            "or replace the footprint explicitly in KiCad"
                        )
                    blockers.append(blocker)
                    continue
            sch_classes = sorted(comp.get("component_classes") or [])
            fp_classes = sorted(board_classes.get(fp["id"].lower()) or [])
            if sch_classes != fp_classes:
                blockers.append({
                    "kind": "unsupported_component_class",
                    "ref": comp["ref"],
                    "id": fp["id"],
                    "schematic_classes": sch_classes,
                    "board_classes": fp_classes,
                    "reason": (f"static component class change on {comp['ref']} ({fp_classes} -> {sch_classes}) "
                               "cannot be persisted through KiCad 10 SWIG; update classes in KiCad directly"),
                })
                continue
            to_update_entries.append((comp, fp))
        else:
            if comp["ref"] in board_by_ref:
                unlinked = not any((f.get("path") or "").strip(" /") for f in board_by_ref[comp["ref"]])
                blockers.append({
                    "kind": "reference_collision",
                    "ref": comp["ref"],
                    "kiid_path": comp["kiid_path"],
                    "existing_ids": sorted(f["id"] for f in board_by_ref[comp["ref"]]),
                    "reason": (f"new component {comp['ref']} ({comp['kiid_path']}) collides with existing board "
                               f"footprint reference {comp['ref']!r} "
                               + ("without a KIID_PATH; preview its repair with `kai pcb relink` and the same run, "
                                  "label and --continue option" if unlinked else "having a different KIID_PATH")),
                })
                continue
            sch_classes = sorted(comp.get("component_classes") or [])
            if sch_classes:
                blockers.append({
                    "kind": "unsupported_component_class",
                    "ref": comp["ref"],
                    "kiid_path": comp["kiid_path"],
                    "schematic_classes": sch_classes,
                    "reason": (f"new component {comp['ref']} declares static component class(es) {sch_classes} "
                               "which cannot be persisted through KiCad 10 SWIG; refusing to drop class membership"),
                })
                continue
            fpid = (comp.get("footprint") or "").strip()
            if not fpid:
                blockers.append({
                    "kind": "missing_footprint_assignment",
                    "ref": comp["ref"],
                    "kiid_path": comp["kiid_path"],
                    "reason": f"component {comp['ref']} has no Footprint field assigned in schematic",
                })
                continue
            resolved = fp_resolver.resolve(fpid, include_hash=True)
            if resolved["status"] != "resolved":
                blockers.append({
                    "kind": "missing_library" if resolved["status"] == "unresolved" else "unchecked_library",
                    "ref": comp["ref"],
                    "fpid": fpid,
                    "status": resolved["status"],
                    "reason": resolved["reason"],
                })
                continue
            try:
                tpl_info = _inspect_footprint_template(Path(resolved["mod_path"]))
            except (OSError, library.SexprError) as exc:
                blockers.append({
                    "kind": "unreadable_footprint_template",
                    "ref": comp["ref"],
                    "fpid": fpid,
                    "reason": f"cannot parse footprint template {resolved['mod_path']}: {exc}",
                })
                continue
            if tpl_info["has_edge_cuts"]:
                blockers.append({
                    "kind": "footprint_outline_modification",
                    "ref": comp["ref"],
                    "fpid": fpid,
                    "reason": (f"footprint template {fpid} contains Edge.Cuts graphics that would alter the "
                               "board outline; stage it manually in KiCad"),
                })
                continue
            tpl_pads = tpl_info["copper_pad_counts"]
            missing_pins = sorted(
                pin for pin, net_name in pin_nets.get(comp["ref"], {}).items()
                if net_name and tpl_pads.get(pin, 0) == 0
            )
            if missing_pins:
                blockers.append({
                    "kind": "missing_footprint_pad",
                    "ref": comp["ref"],
                    "fpid": fpid,
                    "missing_pins": missing_pins,
                    "reason": (f"footprint template {fpid} for {comp['ref']} has no copper pad for schematic "
                               f"pin(s) {missing_pins}"),
                })
                continue
            new_comp_entries.append((comp, resolved, tpl_info))

    # 6. Classify unmatched board footprints (preserve board_only; warn on non-board-only extras, never delete).
    preserved_board_only: list[str] = []
    extra_board_footprints: list[str] = []
    for fp in sorted(board_fps, key=lambda f: (f["ref"], f["id"])):
        if fp["id"].lower() in matched_board_ids:
            continue
        if fp.get("board_only"):
            preserved_board_only.append(fp["ref"])
        else:
            extra_board_footprints.append(fp["ref"])
    if extra_board_footprints:
        warnings.append(
            f"board footprints not in schematic left untouched (deletion deferred past v1): "
            f"{extra_board_footprints}"
        )

    # 7. Build minimal operations and check missing pads, routed-pad splits, and board-wide prospective shorts.
    operations: list[dict[str, Any]] = []
    existing_nets_set = set(geometry.get("nets", []))
    allocated_nets = set(existing_nets_set)
    to_update_summary: list[dict[str, Any]] = []
    kept_position_exclusions: list[str] = []

    # Only an unused net with several copper pads needs the template's real pad copper, which costs a KiCad start.
    split_nc: dict[str, dict[str, Any]] = {}
    for comp, resolved, tpl_info in new_comp_entries:
        unused = Counter()
        for pin, net_name in pin_nets.get(comp["ref"], {}).items():
            if net_name.startswith("unconnected-"):
                unused[net_name] += tpl_info["copper_pad_counts"].get(pin, 0)
        if max(unused.values(), default=0) > 1:
            split_nc[resolved["mod_sha256"]] = resolved
    loaded_pads = template_pads(list(split_nc.values())) if split_nc else {}

    positions = _placement_positions(geometry, len(new_comp_entries))
    for (comp, resolved, tpl_info), pos in zip(new_comp_entries, positions):
        ref = comp["ref"]
        tpl_pads = tpl_info["copper_pad_counts"]
        comp_pins = pin_nets.get(ref, {})
        pad_nets: dict[str, str] = {}
        pad_nc_nets: dict[str, list[str]] = {}
        undecided_pins: list[dict[str, Any]] = []
        pins_by_net: dict[str, list[str]] = defaultdict(list)
        for pin, net_name in sorted(comp_pins.items()):
            if net_name:
                pins_by_net[net_name].append(pin)
        for net_name, pins in pins_by_net.items():
            net_pads = [p for p in loaded_pads.get(resolved["mod_sha256"], ()) if p["number"] in pins]
            if net_name.startswith("unconnected-") and len(net_pads) > 1:
                names, _, undecided, _ = pcb_nc_lands.nc_nets(net_name, net_pads, tolerance, taken=allocated_nets)
                if undecided:
                    at = {p["id"]: p["pos"] for p in net_pads}
                    undecided_pins.append(_undecided_land(
                        ref, _pins(net_pads), net_name,
                        [{**u, "pads": [at[p] for p in u["pads"]]} for u in undecided], tolerance,
                        "In the library footprint, overlap them or move them more than "
                        f"{pcb_nc_lands.clear_gap(tolerance)} mm apart.", fpid=comp["footprint"]))
                    continue
                for pin in pins:
                    pad_nc_nets[pin] = [names[p["id"].lower()] for p in net_pads if p["number"] == pin]
                allocated_nets.update(names.values())
            else:
                pad_nets.update(dict.fromkeys(pins, net_name))
                allocated_nets.add(net_name)
        if undecided_pins:
            blockers.extend(undecided_pins)
            continue
        pad_pins_payload = {
            pin: pin_meta[ref][pin]
            for pin in sorted(pin_meta.get(ref, {}))
            if tpl_pads.get(pin, 0) > 0
        }
        sheetname, sheetfile = _desired_sheet_meta(comp)
        item: dict[str, Any] = {
            "ref": ref,
            "value": comp.get("value") or "",
            "fpid": comp["footprint"],
            "path": comp["kiid_path"],
            "pretty_dir": resolved["pretty_dir"],
            "fp_name": resolved["fp_name"],
            "mod_sha256": resolved["mod_sha256"],
            "pos": pos,
            "rotation": 0.0,
            "side": "F",
            "fields": _desired_fields(comp),
            "flags": _desired_flags(comp, exclude_from_pos_files=tpl_info["exclude_from_pos_files"]),
            "pad_nets": pad_nets,
            "sheetname": sheetname,
            "sheetfile": sheetfile,
        }
        if pad_pins_payload:
            item["pad_pins"] = pad_pins_payload
        if pad_nc_nets:
            item["pad_nc_nets"] = pad_nc_nets
        operations.append({"op": "instantiate_footprint", "item": item})
        to_instantiate.append({
            "ref": ref,
            "value": item["value"],
            "fpid": item["fpid"],
            "path": item["path"],
            "pos": pos,
            "dnp": item["flags"]["dnp"],
            "pad_nets": len(pad_nets) + len(pad_nc_nets),
        })

    copper_nets = {item["id"]: item["net"] for kind in ("tracks", "vias") for item in geometry.get(kind, [])}
    routed_nets = {pid: {copper_nets.get(uid) for uid in (*on["tracks"], *on["vias"])}
                   for pid, on in routed_pads.items()}
    edit_label = selector.partition(":")[2]

    # Track board-wide prospective pad nets across ALL board footprints for cross-footprint short detection.
    board_target_nets: dict[str, str] = {
        pad["id"].lower(): pad["net"]
        for fp in board_fps
        for pad in fp.get("pads", [])
    }
    changed_pad_ids: set[str] = set()
    told_apart: set[frozenset[str]] = set()
    pending_pad_ops: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for comp, fp in to_update_entries:
        fp_id = fp["id"]
        fp_uid = fp_id.lower()
        ref = comp["ref"]
        fp_changes: dict[str, Any] = {"ref": ref, "id": fp_id, "path": fp["path"], "ops": []}

        if fp_uid in approved_alias_fpids:
            alias_spec = approved_alias_fpids[fp_uid]
            operations.append({
                "op": "footprint_fpid",
                "id": fp_id,
                "from_fpid": alias_spec["from_fpid"],
                "fpid": alias_spec["fpid"],
                "mod_sha256": alias_spec["mod_sha256"],
            })
            fp_changes["ops"].append("footprint_fpid")
            fp_changes["fpid_rebound"] = [alias_spec["from_fpid"], alias_spec["fpid"]]

        if fp["value"] != (comp.get("value") or ""):
            operations.append({"op": "footprint_value", "id": fp_id, "value": comp.get("value") or ""})
            fp_changes["ops"].append("footprint_value")

        desired_sn, desired_sf = _desired_sheet_meta(comp)
        if desired_sn or desired_sf:
            if fp.get("sheetname", "") != desired_sn or fp.get("sheetfile", "") != desired_sf:
                operations.append({
                    "op": "footprint_meta",
                    "id": fp_id,
                    "sheetname": desired_sn,
                    "sheetfile": desired_sf,
                })
                fp_changes["ops"].append("footprint_meta")

        desired_f = _desired_fields(comp)
        existing_f = fp.get("fields") or {}
        set_fields = {
            k: v for k, v in sorted(desired_f.items())
            if k not in existing_f or existing_f[k]["text"] != v
        }
        if set_fields:
            operations.append({"op": "footprint_fields", "id": fp_id, "set": set_fields, "remove": []})
            fp_changes["ops"].append("footprint_fields")
            fp_changes["fields_updated"] = sorted(set_fields)

        desired_fl = _desired_flags(comp, exclude_from_pos_files=bool(fp.get("exclude_from_pos_files")))
        if fp.get("exclude_from_pos_files") and comp.get("exclude_from_pos_files") is None:
            kept_position_exclusions.append(ref)
        changed_fl = {k: desired_fl[k] for k in _FLAG_KEYS if bool(fp.get(k)) != desired_fl[k]}
        if changed_fl:
            operations.append({"op": "footprint_flags", "id": fp_id, "flags": changed_fl})
            fp_changes["ops"].append("footprint_flags")
            fp_changes["flags_updated"] = changed_fl

        # Pad net updates (covering all copper pads, duplicate pad numbers, duplicate NC pads, and missing pads).
        comp_pin_nets = pin_nets.get(ref, {})
        tie_groups = net_tie_groups.get(fp_uid, [])
        fp_pads_sorted = sorted(fp.get("pads", []), key=lambda p: (p["number"], p["id"]))
        pad_by_num: dict[str, list[dict[str, Any]]] = defaultdict(list)
        copper_pad_by_num: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for pad in fp_pads_sorted:
            pad_by_num[pad["number"]].append(pad)
            if pad["number"] and pad["id"].lower() in geom_pads:
                copper_pad_by_num[pad["number"]].append(pad)

        # Check every connected/named schematic pin has at least one copper pad on the footprint.
        missing_existing_pins = sorted(
            pin for pin, net_name in comp_pin_nets.items()
            if net_name and pin not in copper_pad_by_num
        )
        if missing_existing_pins:
            blockers.append({
                "kind": "missing_footprint_pad",
                "ref": ref,
                "id": fp_id,
                "fpid": fp["fpid"],
                "missing_pins": missing_existing_pins,
                "reason": (f"board footprint {ref} ({fp['fpid']}) has no copper pad for schematic "
                           f"pin(s) {missing_existing_pins}"),
            })

        # Compute per-pad target net (one NC name per copper land of an unused net, whose pins may be stacked).
        per_pad_target: dict[str, str] = {}
        pads_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for pnum, cpads in sorted(copper_pad_by_num.items()):
            pads_by_net[comp_pin_nets.get(pnum, "")].extend(cpads)
        for base_net, cpads in pads_by_net.items():
            if base_net.startswith("unconnected-"):
                pins = _pins(cpads)
                targets, assumed, undecided, mixed = pcb_nc_lands.nc_nets(
                    base_net, [geom_pads[p["id"].lower()] for p in cpads], tolerance,
                    taken=allocated_nets, routed=routed_nets)
                allocated_nets.update(targets.values())
                per_pad_target.update(targets)
                if undecided:
                    label = edit_label or "<label>"
                    blockers.append(_undecided_land(
                        ref, pins, base_net, undecided, tolerance,
                        f"Give the pads one of {base_net!r}, '{base_net}_1', ... accordingly (pad_net in `kai pcb "
                        f"build <run> {label}{' --continue' if edit_label else ''} --spec <delta.json>`), then run "
                        f"`kai pcb sync <run> {label} --continue` on that copy.", id=fp_id))
                for pair in assumed:
                    a, b = (p.lower() for p in pair["pads"])
                    one = geom_pads[a]["net"] == geom_pads[b]["net"]
                    if not one:
                        told_apart.add(frozenset((a, b)))
                    warnings.append(
                        f"{ref}.{pins}: pads {' and '.join(pair['pads'])} are {pair['gap_mm']} mm apart on "
                        f"{pair['layer']}, too close to tell whether they touch; their nets say "
                        + ("one land" if one else "separate lands"))
                for land in mixed:
                    held = {(p["number"], targets[p["id"].lower()]) for p in land}
                    short = any(pin != other and net != net2 for (pin, net), (other, net2) in combinations(held, 2))
                    warnings.append(
                        f"{ref}.{pins}: touching pads {[p['id'] for p in land]} keep the nets "
                        f"{sorted({net for _, net in held})}, which their tracks or vias carry"
                        + (". KiCad reports a short where pads of different pins with different nets touch: give these "
                           "pads and their tracks one net" if short else ""))
            else:
                for pad in cpads:
                    per_pad_target[pad["id"].lower()] = base_net

        pad_ops_for_fp: list[dict[str, Any]] = []
        for pad in fp_pads_sorted:
            puid = pad["id"].lower()
            if puid not in per_pad_target:
                continue
            target_net = per_pad_target[puid]
            board_target_nets[puid] = target_net
            if pad["net"] == target_net:
                continue
            if puid in routed_pads:
                blockers.append({
                    "kind": "routed_pad_net_split",
                    "ref": ref,
                    "pad_number": pad["number"],
                    "pad_id": pad["id"],
                    "current_net": pad["net"],
                    "target_net": target_net,
                    "tracks": routed_pads[puid]["tracks"],
                    "vias": routed_pads[puid]["vias"],
                    "reason": (f"pad {ref}.{pad['number']} ({pad['id']}) is connected to routed copper "
                               f"(tracks={len(routed_pads[puid]['tracks'])}, vias={len(routed_pads[puid]['vias'])}); "
                               f"refusing net change {pad['net']!r} -> {target_net!r}"),
                })
                continue
            if fp.get("is_net_tie") and tie_groups:
                routed_peers = []
                for grp in tie_groups:
                    if pad["number"] in grp:
                        for peer_num in sorted(grp):
                            for peer_pad in pad_by_num.get(peer_num, []):
                                if peer_pad["id"].lower() in routed_pads:
                                    routed_peers.append(f"{ref}.{peer_num}")
                if routed_peers:
                    blockers.append({
                        "kind": "net_tie_conflict",
                        "ref": ref,
                        "pad_number": pad["number"],
                        "pad_id": pad["id"],
                        "current_net": pad["net"],
                        "target_net": target_net,
                        "routed_tie_peers": sorted(set(routed_peers)),
                        "reason": (f"Net-Tie footprint {ref} has routed copper on tied pad(s) "
                                   f"{sorted(set(routed_peers))}; refusing pad net change on {ref}.{pad['number']}"),
                    })
                    continue
            changed_pad_ids.add(puid)
            pad_ops_for_fp.append({"op": "pad_net", "id": pad["id"], "net": target_net})

        if pad_ops_for_fp:
            pending_pad_ops.append((fp_changes, {"ops": pad_ops_for_fp}))
        if fp_changes["ops"] or pad_ops_for_fp:
            to_update_summary.append(fp_changes)

    # Board-wide prospective pad-to-pad short detection (same-footprint non-tie AND cross-footprint).
    short_hits = _board_prospective_pad_shorts(
        board_fps, geom_pads, board_target_nets, changed_pad_ids, net_tie_groups, tolerance, told_apart)
    if short_hits:
        blocked_pad_ids = {p["id"].lower() for hit in short_hits for p in hit["pads"]}
        blockers.append({
            "kind": "net_tie_conflict",
            "shorts": short_hits,
            "reason": ("proposed pad net changes assign different nets to physically touching copper pads "
                       "(outside any declared same-footprint net-tie group)"),
        })
    else:
        blocked_pad_ids = set()

    for fp_changes, bundle in pending_pad_ops:
        kept = [op for op in bundle["ops"] if op["id"].lower() not in blocked_pad_ids]
        if kept:
            operations.extend(kept)
            fp_changes["ops"].append("pad_net")
            fp_changes["pad_net_updates"] = len(kept)
    to_update_summary = [entry for entry in to_update_summary if entry["ops"]]

    new_nets = sorted(set().union(*map(pcb_build.operation_nets, operations)) - existing_nets_set - {""})
    delta = {
        "schema": DELTA_SCHEMA,
        "input_hashes": hashes,
        "new_nets": new_nets,
        "operations": operations,
    }
    return SyncPlan(
        selector=selector,
        board=pcb,
        schematic=sch,
        input_hashes=hashes,
        delta=delta,
        blockers=blockers,
        warnings=warnings,
        to_instantiate=to_instantiate,
        to_update=to_update_summary,
        preserved_board_only=sorted(preserved_board_only),
        excluded_from_board=excluded_from_board,
        extra_board_footprints=sorted(extra_board_footprints),
        matched_count=len(matched_board_ids),
        schematic_hashes=dict(schematic_hashes or {}),
        tree_root=tree_root,
        allow_missing_outline=allow_missing_outline,
        kept_position_exclusions=sorted(kept_position_exclusions),
    )


def _verify_schematic_unchanged(plan: SyncPlan) -> None:
    if plan.tree_root is None or not plan.schematic_hashes:
        return
    live_hashes, outside = _schematic_hierarchy_hashes(plan.schematic, plan.tree_root)
    if outside or live_hashes != plan.schematic_hashes:
        raise pcb_build.BuildError(
            "/schematic",
            "schematic hierarchy changed during sync; re-run `kai pcb sync` against the updated schematic",
        )


def _parity_check(run: Run, pcb: Path, timeout: float) -> dict[str, Any]:
    """Run schematic-parity DRC into a private temp folder without modifying work/ or reports/."""
    temp = pcb_io.allocate_temp(run, "pcb-sync-parity")
    try:
        summary = board_lib.run_drc(pcb, temp, "sync-parity")
        return {
            "parity_count": summary.get("parity_count", 0),
            "parity": summary.get("parity", []),
            "unconnected_count": summary.get("unconnected_count", 0),
        }
    finally:
        if os.path.lexists(temp):
            try:
                core.remove_tree(temp, run.path)
            except Exception:
                pass


def sync(run: Run, label: str, *, continue_edit: bool = False, dry_run: bool = False,
         allow_alias_fpid: bool = False, timeout: float = 600.0) -> SyncOutcome:
    """Plan and (unless dry_run, blocked, or 0-op idempotent) execute schematic-to-PCB sync."""
    pcb_io._label(label)
    edit._refuse_applied(run, label)
    plan = plan_sync(run, label=label, continue_edit=continue_edit,
                     allow_alias_fpid=allow_alias_fpid, timeout=timeout)
    if plan.blockers:
        return SyncOutcome(
            ok=False, exit_code=2, label=label, selector=plan.selector,
            dry_run=dry_run, changed=False, idempotent=False, plan=plan,
            warnings=list(plan.warnings),
        )
    if dry_run:
        return SyncOutcome(
            ok=True, exit_code=0, label=label, selector=plan.selector,
            dry_run=True, changed=False, idempotent=(len(plan.delta["operations"]) == 0),
            plan=plan, warnings=list(plan.warnings),
        )
    if not plan.delta["operations"]:
        _verify_schematic_unchanged(plan)
        parity = _parity_check(run, plan.board, timeout)
        _verify_schematic_unchanged(plan)
        return SyncOutcome(
            ok=True, exit_code=0, label=label, selector=plan.selector,
            dry_run=False, changed=False, idempotent=True, plan=plan,
            parity=parity, warnings=list(plan.warnings),
        )
    _verify_schematic_unchanged(plan)
    built = pcb_build.build(
        run, label, plan.delta, continue_edit=continue_edit, timeout=timeout,
        sync_mode=True, allow_missing_outline=plan.allow_missing_outline,
        pre_publish_check=lambda: _verify_schematic_unchanged(plan),
    )
    drc_copy = (built.edit_report.get("drc") or {}).get("copy") or {}
    parity = {
        "parity_count": drc_copy.get("parity", 0),
        "unconnected_count": drc_copy.get("unconnected", 0),
    }
    return SyncOutcome(
        ok=True, exit_code=0, label=label, selector=plan.selector,
        dry_run=False, changed=True, idempotent=False, plan=plan, build=built,
        parity=parity, warnings=[*plan.warnings, *built.result.get("warnings", [])],
    )
