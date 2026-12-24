"""Validated scratch builder (P8): a kai.pcb-delta/1 applied to a run's scratch edit copy, then kai edit's check.

Public API (CLI wiring belongs to P10; callers own the run lock):
  load_delta(path) -> dict                         strict JSON: duplicate keys and NaN/Infinity refused
  resolve_id(geometry, ref, number=None) -> str    ref / pad-number selector -> exact UUID
  check_delta(delta, geometry, *, input_hashes=None) -> list[int]
                                                   whole-delta validation; operation indices in execution order
  verify_changes(before, after, delta, generated) -> list[dict]
                                                   independent check of the executed edit; its exact changes
  item_changes(before, after, delta, generated)    the item comparison under it, with every unexplained field
  unmet_operations(before, after, delta, generated, entries)
                                                   the requested values under it that the board does not hold
  extract_source(run, board, hashes, temp, timeout, *, fills="saved") -> (board copy, geometry file, geometry)
  apply_and_verify(run, source_board, source_path, before, delta, order, out_board, temp, timeout)
      -> (after, out_hashes, payload)              steps 2 and 4 below, shared with the grid router
                                                   (kailib.pcb_route), which writes no edit copy
  build(run, label, delta, *, continue_edit=False, timeout=600, strict=False) -> Build

build, in order:
1. Before any write it refuses a run that is not a project, an invalid or applied label, an existing copy
   (fresh build) or, when continuing, a missing copy or one whose work/ changed since it was prepared, and a
   delta whose board/project/rules hashes are not those of the input: work/'s PCB for a fresh build, the
   unapplied copy's PCB when continuing.
2. In a private tmp/pcb-build-<id>/ it copies the input with its sidecars, extracts it with KiCad (complete,
   saved fills, TOLERANCE) and validates the whole delta against that geometry (check_delta). Invalid
   specs fail here, with nothing written outside tmp/.
3. A fresh build prepares the copy with edit.edit_prepare; the copy's PCB must have the bound hashes.
4. pcb_delta_ops.py (KiCad) applies the operations in execution order (remove, placement through
   kicad_ops.apply_placements, reference text, rule areas, pad/track nets, added segments/vias, refill; the
   delta's own order within a phase) to a new board in tmp/, reloads and extracts it, and verify_changes
   checks that exactly the requested items changed, as requested.
5. Only then the copy's PCB is replaced (history._atomic_copy; never work/), provided the copy and work/
   did not change meanwhile, and edit.edit_check runs: its acceptance gate (containment, strict DRC, style,
   rule relaxation) stays authoritative, and `kai edit --apply` applies nothing it blocks. A pad-net change
   is board-only (no schematic or firmware change): the build is refused when the checked copy has any
   schematic parity diagnostic that work's own DRC (run afresh) lacks, matched by identity as pcb_drc_diff
   matches them, so its parity failures cannot be dismissed as an approved DRC regression and a repaired
   mismatch cannot hide a new one. Schematic links alone change no reference and no net, so they are compared
   with the board they are added to: KiCad finds parts by reference, and one corrected in the copy before
   makes diagnostics that only the next sync clears.
6. A failure after step 3 undoes the build from what it keeps in memory: a fresh copy is deleted, a continued
   copy gets its previous PCB back, reports/edit-<label>.json and the check's reports/edit-<label>/ their
   previous content. The record goes to scratch/edit/<label>/kai-pcb-build/<NNN>/ (delta.json,
   result.json); tmp/ is removed once the check passed (failing to remove it is a warning in the result,
   never a failure of the done build) and kept on failure for its logs. When verify_changes refused the edit,
   pcb_build_diag then explains it in scratch/pcb/build-diagnosis-<id>/; the error raised stays the same.
Nothing is applied to work/: that stays `kai edit <run> <label> --apply --reason ...` after approval.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import copy
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time

from shapely.geometry import MultiPolygon, Polygon

from . import board as board_lib, core, edit, pcb_io, pcb_nc_lands, operation_context
from .board import critical_set
from .history import _atomic_copy
from .pcb_contract import (DELTA_SCHEMA, PATCH_SCHEMA, ContractError, _polygons, result_envelope, validate_delta,
                           validate_delta_result, validate_geometry)
from .pcb_diff import _Compare
from .pcb_drc_diff import drc_diff
from .pcb_motion import FOOTPRINT_ROTATION, NM, _angle, _Motion, _unexplained


MODEL_VERSION = "kai.pcb-build/1"
# KiCad's default max error. P2 reports courtyards as unsupported below it, and the source must be complete.
TOLERANCE = 0.005
RECORDS = "kai-pcb-build"  # under the edit copy, beside kai-edit.json: outside the copied project trees
DELTA_OPS = core.OPS.with_name("pcb_delta_ops.py")
PHASES = {
    "remove": 0,
    "instantiate_footprint": 1,
    "placement": 2,
    "reference_text": 3,
    "footprint_value": 3,
    "footprint_fields": 3,
    "footprint_flags": 3,
    "footprint_meta": 3,
    "footprint_link": 3,
    "footprint_fpid": 3,
    "rule_area_translate": 4,
    "rule_area_replace": 4,
    "pad_net": 5,
    "track_net": 5,
    "add_segment": 6,
    "add_via": 6,
    "refill": 7,
}
_SYNC_META_OPS = frozenset((
    "instantiate_footprint", "footprint_value", "footprint_fields", "footprint_flags", "footprint_meta",
    "footprint_link", "footprint_fpid",
))
_OUTLINE_OPTIONAL_OPS = frozenset((*_SYNC_META_OPS, "pad_net"))
KINDS = ("footprints", "pads", "tracks", "vias", "zones", "non_copper_pads", "copper_graphics")
DIAGNOSIS_S = 30.0  # wall clock for explaining a rejected edit (pcb_build_diag)
MAX_NM = 2**31 - 1  # KiCad stores coordinates and sizes as 32-bit integer nanometres
ARC_RADIUS_LIMIT_NM = 2**30  # measured with KiCad 10.0.7: PCB_ARC.GetLength is wrong for arcs beyond it
TEXT_ROTATION = 1e-8


@dataclass(frozen=True)
class Rejection:
    """What verify_changes refused, for pcb_build_diag: its arguments and the delta's execution order."""

    before: dict
    after: dict
    delta: dict
    order: list
    generated: list
    generated_entries: list
    compiled: bool  # delta was derived from a kai.pcb-delta/2 patch


class BuildError(ContractError):
    """Execution failed or did not produce exactly the validated edit; the copy was not left changed."""

    rejection: Rejection | None = None  # set when verify_changes refused the executed edit


@dataclass(frozen=True)
class Build:
    """A completed build: the edit copy holds the verified board and kai edit's check ran on it."""

    result: dict  # kai.pcb-result/1 envelope; data is the delta result (validate_delta_result)
    source: dict  # canonical geometry the delta was validated against: the result's delta_source
    record: Path  # scratch/edit/<label>/kai-pcb-build/<NNN>/ holding delta.json and result.json
    edit_report: dict  # edit.edit_check report of the copy, as in reports/edit-<label>.json
    applied_entries: list | None = None  # optional per-op executor entries (e.g. pad_ids, field_ids)
    metadata_changes: list | None = None  # verified footprint metadata/DNP/sheet changes
    locked_metadata_changes: list | None = None  # locked footprint UUIDs whose metadata changed

    @property
    def blocking(self) -> list:
        """The acceptance gate's refusals: kai edit --apply does not apply the copy while any remain."""
        return self.edit_report["acceptance"]["blocking"]


def load_delta(path) -> dict:
    """Read a delta file strictly: duplicate keys and NaN/Infinity constants are refused, never resolved."""
    if hazard := core.path_hazard(str(path)):
        raise pcb_io.PCBIOError("/spec", hazard)
    path = Path(path)
    if not path.is_file():
        raise pcb_io.PCBIOError("/spec", "delta file not found")

    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ContractError("", f"duplicate JSON key {key!r}")
            out[key] = value
        return out

    def constant(name):
        raise ContractError("", f"non-finite JSON number {name}")

    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique, parse_constant=constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError("", f"invalid JSON: {exc}") from None


def resolve_id(geometry: dict, ref: str, number: str | None = None) -> str:
    """Exact UUID of footprint `ref`, or of its copper pad `number`; a missing or ambiguous selector fails."""
    found = [f for f in geometry["footprints"] if f["ref"] == ref]
    if len(found) != 1:
        raise ContractError("/ref", "ambiguous footprint reference" if found else "unknown footprint reference")
    if number is None:
        return found[0]["id"]
    owner = found[0]["id"].lower()
    pads = [p for p in geometry["pads"] if p["footprint"].lower() == owner and p["number"] == number]
    if len(pads) != 1:
        raise ContractError("/number", "ambiguous pad number" if pads else "unknown pad number")
    return pads[0]["id"]


def _nm(value, path, *, dimension=False) -> int:
    """KiCad's integer nanometres of a mm value, rounded as the executor rounds them (kicad_ops.to_nm);
    a value outside KiCad's range, or a size below 1 nm, fails."""
    if not abs(value) <= MAX_NM / 1e6:
        raise ContractError(path, "outside KiCad's 32-bit nanometre range")
    nm = round(float(value) * 1e6)
    if dimension and nm < 1:
        raise ContractError(path, "size rounds below KiCad's 1 nm resolution")
    return nm


def _point_nm(point, path) -> list:
    return [_nm(v, f"{path}/{i}") for i, v in enumerate(point)]


def _region(polygons, path):
    """Polygons KiCad stores as given: in range, still simple at 1 nm, holes inside their outline, polygons
    disjoint. Nothing is repaired."""
    def ring(points, p):
        return [[n / 1e6 for n in _point_nm(pt, f"{p}/{j}")] for j, pt in enumerate(points)]
    exact = [{"outer": ring(poly["outer"], f"{path}/{i}/outer"),
              "holes": [ring(hole, f"{path}/{i}/holes/{k}") for k, hole in enumerate(poly["holes"])]}
             for i, poly in enumerate(polygons)]
    _polygons(exact, path)
    shapes = [Polygon(poly["outer"], poly["holes"]) for poly in exact]
    for i, shape in enumerate(shapes):
        if not shape.is_valid:
            raise ContractError(f"{path}/{i}", "holes must lie inside the outline without overlapping")
    if not MultiPolygon(shapes).is_valid:
        raise ContractError(path, "polygons overlap")


def _critical_warning(payload: dict) -> str:
    ids = set(payload["critical_net_changes"])
    hit = [(c["before"], c["after"]) for c in payload["changes"] if c["id"] in ids]
    nets = sorted({side["net"] for pair in hit for side in pair if side and side.get("net")})
    fills = sum(1 for b, a in hit if b and a and {k for k in b.keys() | a.keys() if b.get(k) != a.get(k)} == {"fills"})
    return (f"items on critical nets changed: {len(hit)} on {', '.join(nets)}"
            + (f"; {fills} of them only in the zone fill" if fills else ""))


def _check_arc(start: list[int], mid: list[int], end: list[int], path: str) -> None:
    """Refuse an arc (nm) whose length KiCad 10.0.7 measures differently from its three points."""
    def dot(p, a, b):
        return (a[0] - p[0]) * (b[0] - p[0]) + (a[1] - p[1]) * (b[1] - p[1])
    cross = (mid[0] - start[0]) * (end[1] - start[1]) - (mid[1] - start[1]) * (end[0] - start[0])
    if cross == 0:
        raise ContractError(path, "arc points are collinear at 1 nm")
    if dot(start, mid, end) <= 0 or dot(end, mid, start) <= 0:  # inscribed angle of at least 90 degrees
        raise ContractError(path, "half of the arc or more lies on one side of mid; give the middle of the arc")
    if math.dist(start, mid) * math.dist(mid, end) * math.dist(end, start) / (2 * abs(cross)) >= ARC_RADIUS_LIMIT_NM:
        raise ContractError(path, "arc is too flat for KiCad (radius of 1073 mm or more); use a straight segment")


def operation_nets(op: dict) -> set:
    """The nets an operation puts on copper."""
    item = op.get("item") or {}
    if op["op"] == "instantiate_footprint":
        return {*item["pad_nets"].values(), *(n for names in (item.get("pad_nc_nets") or {}).values() for n in names)}
    return {source["net"] for source in (op, item) if "net" in source}


def check_delta(delta: dict, geometry: dict, *, input_hashes=None,
                allow_missing_outline: bool = False) -> list:
    """Validate the whole delta before any mutation; return its operation indices in execution order.

    On top of validate_delta (P1: fields, hashes, exact UUIDs, conflicts, declared nets, finite numbers,
    simple rings, rule areas only) this executor requires KiCad's coordinate range and 1 nm resolution,
    drills smaller than vias after rounding, valid replacement outlines and via copper (on every layer of a
    new via's span), a unique reference for placement (kicad_ops.apply_placements is keyed by it),
    board-owned zones (footprint zones change only with their footprint), and every declared net used.
    """
    if isinstance(delta, dict) and delta.get("schema") == PATCH_SCHEMA:
        from .pcb_patch import compile_delta, validate_patch
        validate_patch(delta, geometry, input_hashes=input_hashes)
        return compile_delta(delta, geometry).order
    if allow_missing_outline and isinstance(delta, dict):
        if any(isinstance(op, dict) and op.get("op") not in _OUTLINE_OPTIONAL_OPS
               for op in (delta.get("operations") or [])):
            raise ContractError("/operations",
                                "missing board outline is permitted only for footprint/metadata/pad-net sync ops")
    validate_delta(delta, geometry, input_hashes=input_hashes, allow_missing_outline=allow_missing_outline)
    footprints = {f["id"].lower(): f for f in geometry["footprints"]}
    refs = Counter(f["ref"] for f in geometry["footprints"])
    zones = {z["id"].lower(): z for z in geometry["zones"]}
    used = set()
    operations = delta["operations"]
    for i, op in enumerate(operations):
        p, name, uid = f"/operations/{i}", op["op"], op.get("id", "").lower()
        used |= operation_nets(op)
        if uid in zones and zones[uid]["footprint"] is not None:
            raise ContractError(p + "/id", "zone belongs to a footprint and changes only with it")
        if name == "instantiate_footprint":
            item, q = op["item"], p + "/item"
            _point_nm(item["pos"], q + "/pos")
            pretty_dir = Path(item["pretty_dir"])
            mod_path = pretty_dir / f"{item['fp_name']}.kicad_mod"
            if core.path_hazard(str(pretty_dir)) or core.path_hazard(str(mod_path)):
                raise ContractError(q + "/pretty_dir", "unsafe footprint template path")
            if not pretty_dir.is_dir() or not mod_path.is_file():
                raise ContractError(q + "/pretty_dir", f"footprint template not found: {mod_path}")
            if not core.inside_unlinked(mod_path, Path(mod_path.anchor)):
                raise ContractError(q + "/pretty_dir", "footprint template path traverses a symlink or junction")
            if core.sha256_file(mod_path).lower() != item["mod_sha256"].lower():
                raise ContractError(q + "/mod_sha256", "footprint template SHA-256 mismatch")
        elif name == "placement":
            if refs[footprints[uid]["ref"]] != 1:
                raise ContractError(p + "/id", "footprint reference is not unique; placement needs a unique one")
            _point_nm(op["value"][:2], p + "/value")
        elif name == "reference_text":
            _point_nm(op["pos"], p + "/pos")
        elif name == "rule_area_translate":
            dx, dy = (n / 1e6 for n in _point_nm(op["offset"], p + "/offset"))
            for poly in zones[uid]["outline"]:
                for ring in [poly["outer"], *poly["holes"]]:
                    for x, y in ring:
                        _point_nm([x + dx, y + dy], p + "/offset")
        elif name == "rule_area_replace":
            _region(op["outline"], p + "/outline")
        elif name == "add_segment":
            item, q = op["item"], p + "/item"
            start, end = _point_nm(item["start"], q + "/start"), _point_nm(item["end"], q + "/end")
            if start == end:
                raise ContractError(q + "/end", "segment has zero length at 1 nm")
            if item["kind"] == "arc":
                mid = _point_nm(item["mid"], q + "/mid")
                _check_arc(start, mid, end, q + "/mid")
            _nm(item["width"], q + "/width", dimension=True)
        elif name == "add_via":
            item, q = op["item"], p + "/item"
            _point_nm(item["pos"], q + "/pos")
            if (_nm(item["drill"], q + "/drill", dimension=True)
                    >= _nm(item["diameter"], q + "/diameter", dimension=True)):
                raise ContractError(q + "/drill", "drill must be smaller than the via at 1 nm")
            for layer, polygons in item["copper"].items():
                if not polygons:
                    raise ContractError(f"{q}/copper/{layer}", "a new via has copper on every layer of its span")
                _region(polygons, f"{q}/copper/{layer}")
    for j, net in enumerate(delta["new_nets"]):
        if net not in used:
            raise ContractError(f"/new_nets/{j}", "declared net is not used by any operation")
    return sorted(range(len(operations)), key=lambda i: PHASES[operations[i]["op"]])


def _close(a, b) -> bool:
    return len(a) == len(b) and all(abs(x - y) <= NM for x, y in zip(a, b))


def _flash_only(x, y) -> bool:
    """Pad/via copper differing only by layers that switch between flashed and not (KiCad connectivity)."""
    pairs = [(x["copper"], y["copper"])]
    states = (x.get("copper_by_fill"), y.get("copper_by_fill"))
    if (states[0] is None) != (states[1] is None):
        return False
    for state in ("saved", "refilled") if states[0] is not None else ():
        a, b = states[0][state], states[1][state]
        if (a is None) != (b is None):
            return False
        if a is not None:
            pairs.append((a, b))
    return all(set(a) == set(b) and all(a[l] == b[l] or bool(a[l]) != bool(b[l]) for l in a) for a, b in pairs)


def _added(kind, item, y, tolerance):
    """The fields in which an added track or via differs from its declared item: KiCad scalars to 1 nm, via copper
    within tolerance."""
    checks = [("net", y["net"] == item["net"]), ("locked", y["locked"] is False), ("group", y["group"] is None)]
    if kind == "tracks":
        checks += [("kind", y["kind"] == item["kind"]), ("layer", y["layer"] == item["layer"]),
                   ("mid", item["kind"] == "segment" or "mid" in y and _close(y["mid"], item["mid"])),
                   ("start", _close(y["start"], item["start"])), ("end", _close(y["end"], item["end"])),
                   ("width", abs(y["width"] - item["width"]) <= NM)]
    else:
        polygons = _Compare(tolerance)
        checks += [("kind", y["kind"] == item["kind"]), ("layers", y["layers"] == item["layers"]),
                   ("pos", _close(y["pos"], item["pos"])), ("diameter", abs(y["diameter"] - item["diameter"]) <= NM),
                   ("drill", abs(y["drill"] - item["drill"]) <= NM),
                   ("copper", set(y["copper"]) == set(item["copper"]) and all(
                       polygons.polygons(item["copper"][l], y["copper"][l]) is not None for l in item["copper"]))]
    return [field for field, ok in checks if not ok]


def _items(geometry: dict) -> dict:
    """{kind: {lower-case UUID: item}} of the kinds an edit is checked on."""
    return {k: {i["id"].lower(): i for i in geometry.get(k, [])} for k in KINDS}


def _motions(before: dict, delta: dict, old_items: dict, new_items: dict) -> dict:
    """{footprint UUID: its _Motion} of the placed footprints still on the board."""
    return {uid: _Motion(old_items["footprints"][uid], new_items["footprints"][uid], op["value"][2], before["layers"])
            for op in delta["operations"] if op["op"] == "placement"
            for uid in [op["id"].lower()] if uid in new_items["footprints"]}


def item_changes(before: dict, after: dict, delta: dict, generated: list, *, generated_entries: list | None = None):
    """Every item the edit changed or placed, in KINDS, then UUID order, as (kind, uid, before, after, faults).

    faults iterates lazily over what no operation of the delta explains, as (field, reason); field is None for a
    whole item. verify_changes refuses the first one; pcb_build_diag lists them all. Arguments and tolerances are
    verify_changes'.
    """
    ops = delta["operations"]
    entries = generated_entries if generated_entries is not None else [None] * len(ops)

    def targets(*names):
        return {op["id"].lower(): op for op in ops if op["op"] in names}
    removed, placed, texts = targets("remove"), targets("placement"), targets("reference_text")
    areas, nets = targets("rule_area_translate", "rule_area_replace"), targets("pad_net", "track_net")
    added = {generated[i].lower(): op for i, op in enumerate(ops)
             if op["op"] in ("add_segment", "add_via") and generated[i]}
    instantiated = {}
    for i, op in enumerate(ops):
        if op["op"] != "instantiate_footprint" or not generated[i]:
            continue
        for gid in (entries[i] or {}).get("geometry_ids", [generated[i]]):
            instantiated[gid.lower()] = (generated[i].lower(), op["item"])
    refill = any(op["op"] == "refill" for op in ops)
    old_items, new_items = _items(before), _items(after)
    motions = _motions(before, delta, old_items, new_items)
    tolerance = before["provenance"]["tolerance"]

    def instantiated_faults(kind, uid, y):
        fp_uid, item = instantiated[uid]
        if kind == "footprints":
            if uid != fp_uid:
                yield None, "unexpected footprint UUID added by instantiate_footprint"
            elif not (y["ref"] == item["ref"] and _close(y["pos"], item["pos"])
                      and _angle(y["rotation"], item["rotation"], FOOTPRINT_ROTATION) and y["side"] == item["side"]):
                yield None, "instantiated footprint differs from requested placement/ref"
        elif kind in ("pads", "non_copper_pads", "zones", "copper_graphics"):
            if (y.get("footprint") or "").lower() != fp_uid:
                yield None, "instantiated child item does not belong to its footprint"
            if kind == "pads":
                pad_nc_nets = item.get("pad_nc_nets") or {}
                if y["number"] in pad_nc_nets:
                    if y["net"] not in pad_nc_nets[y["number"]]:
                        yield "net", "instantiated duplicate NC pad net differs from request"
                elif y["number"] in item["pad_nets"] and y["net"] != item["pad_nets"][y["number"]]:
                    yield "net", "instantiated pad net differs from request"
        else:
            yield None, "unexpected item kind added by instantiate_footprint"

    def faults(kind, uid, x, y, motion):
        if y is None:
            if uid not in removed:
                yield None, "removed without a remove operation"
        elif x is None:
            op = added.get(uid)
            if op is not None and kind == ("tracks" if op["op"] == "add_segment" else "vias"):
                for field in _added(kind, op["item"], y, tolerance):
                    yield field, "added item differs from the declared one"
            elif op is None and uid in instantiated:
                yield from instantiated_faults(kind, uid, y)
            else:
                yield None, "added without an add operation"
        else:
            skip = {"pos", "rotation", "side"} if kind == "footprints" and uid in placed else set()
            if kind == "footprints" and uid in texts:
                skip.add("reference_text")
            if uid in nets:
                skip.add("net")
            if uid in areas:
                skip.add("outline")
            if refill and kind == "zones" and not x["rule_area"]:
                skip.add("fills")
            if motion is not None:
                for field in _unexplained(kind, x, y, motion, skip, tolerance):
                    yield field, "does not follow its footprint's placement"
                return
            unexplained = {f for f in set(x) | set(y) if x.get(f) != y.get(f)} - skip
            if (unexplained and kind in ("pads", "vias") and unexplained <= {"copper", "copper_by_fill"}
                    and _flash_only(x, y)):
                return
            for field in sorted(unexplained):
                yield field, "changed without an operation that sets it"

    for kind in KINDS:
        for uid in sorted(set(old_items[kind]) | set(new_items[kind])):
            x, y = old_items[kind].get(uid), new_items[kind].get(uid)
            motion = motions.get(uid if kind == "footprints" else ((x or y).get("footprint") or "").lower())
            if x != y or motion is not None:
                yield kind, uid, x, y, faults(kind, uid, x, y, motion)


def verify_changes(before: dict, after: dict, delta: dict, generated: list, *,
                   generated_entries: list | None = None) -> list:
    """Check, independently of the executor, that `after` is `before` changed exactly as `delta` asks.

    generated[i] is the UUID KiCad gave the item added by operation i (None for other operations). An
    unchanged item must be identical. A placed footprint and every item it owns must be where its rigid motion
    (_Motion) takes them, every other field unchanged: a no-op placement leaves them as they were. Any other
    changed item must be a target whose changed fields are those its operation sets, pad/via copper that only
    switches layers between flashed and not, or a copper zone fill after a refill. Requested values must hold
    in `after` to KiCad's nanometre (footprint rotations to their 4 decimals); an added via's copper must
    match the declared copper within the source extraction tolerance. Returns [{id, before, after}] in KINDS,
    then UUID order. Raises BuildError at the first difference.
    """
    old, new = before["provenance"], after["provenance"]
    for key in ("tolerance", "fill_mode", "kicad_version", "simulated_removals"):
        if old[key] != new[key]:
            raise BuildError("/provenance/" + key, "the result was not extracted like the source")
    for key in ("units", "frame", "layers", "outline"):
        if before[key] != after[key]:
            raise BuildError("/" + key, "board-level geometry changed")
    declared = set(delta["new_nets"])
    if extra := sorted(set(after["nets"]) - set(before["nets"]) - declared):
        raise BuildError("/nets", f"undeclared nets after the edit: {extra}")
    if missing := sorted(declared - set(after["nets"])):
        raise BuildError("/new_nets", f"declared nets missing after the edit: {missing}")
    changes = []
    for kind, uid, x, y, faults in item_changes(before, after, delta, generated, generated_entries=generated_entries):
        if fault := next(faults, None):
            field, reason = fault
            raise BuildError(f"/{kind}/{uid}" + (f"/{field}" if field is not None else ""), reason)
        if x != y:
            changes.append({"id": (y or x)["id"], "before": x, "after": y})
    entries = generated_entries if generated_entries is not None else [None] * len(delta["operations"])
    if unmet := next(unmet_operations(before, after, delta, generated, entries), None):
        raise BuildError(*unmet)
    return changes


def _nc_land_fault(pads: list, tolerance: float):
    """Why `pads`, the saved copper pads of an unused net, do not carry one name per copper land; None when they do."""
    lands, _, _ = pcb_nc_lands.lands(pads, tolerance)
    for land in lands:
        if len(held := sorted({p["net"] for p in land})) > 1:
            return (f"pads {[p['id'] for p in land]} are one land but get the nets {held}; plan this footprint again "
                    "with `kai pcb sync`")
    if len(lands) > len({p["net"] for p in pads}):
        return f"separate lands share a net: {[p['net'] for p in pads]}"
    return None


def unmet_operations(before: dict, after: dict, delta: dict, generated: list, entries: list):
    """Every requested value `after` does not hold, as (path, reason) in the delta's order; verify_changes refuses the
    first one. Arguments and tolerances are verify_changes'."""
    ops = delta["operations"]
    old_items, new_items = _items(before), _items(after)
    motions = _motions(before, delta, old_items, new_items)
    targets = {"placement": "footprints", "reference_text": "footprints", "rule_area_translate": "zones",
               "rule_area_replace": "zones", "pad_net": "pads", "track_net": "tracks"}
    for i, op in enumerate(ops):
        p, name, uid = f"/operations/{i}", op["op"], op.get("id", "").lower()
        if name in targets and uid not in new_items[targets[name]]:
            yield p, "its item is not on the board"
        elif name == "remove":
            if any(uid in new_items[k] for k in KINDS):
                yield p + "/id", "item is still on the board"
        elif name == "instantiate_footprint":
            if generated[i] is None or generated[i].lower() not in new_items["footprints"]:
                yield p, "instantiated footprint is not on the board"
            entry = entries[i] or {}
            for pad_uid in entry.get("pad_ids", []):
                pu = pad_uid.lower()
                if pu not in new_items["pads"] and pu not in new_items["non_copper_pads"]:
                    yield p, f"instantiated pad {pad_uid} is not on the board"
            copper = [new_items["pads"][u] for u in map(str.lower, entry.get("pad_ids", [])) if u in new_items["pads"]]
            requested, unused = op["item"].get("pad_nc_nets") or {}, defaultdict(list)
            for pad in copper:
                if pad["number"] in requested:  # pins stacked on one unused net share its lands
                    unused[re.sub(r"_\d+$", "", pad["net"])].append(pad)
            for number, names in requested.items():
                if (nets := [pad["net"] for pad in copper if pad["number"] == number]) != names:
                    yield f"{p}/item/pad_nc_nets/{number}", f"pads have the nets {nets}"
            for pads in unused.values():
                if fault := _nc_land_fault(pads, before["provenance"]["tolerance"]):
                    yield f"{p}/item/pad_nc_nets", fault
        elif name == "placement":
            fp, (x, y, rotation, side) = new_items["footprints"][uid], op["value"]
            if not (_close(fp["pos"], [x, y]) and _angle(fp["rotation"], rotation, FOOTPRINT_ROTATION)
                    and fp["side"] == side):
                yield p + "/value", f"footprint is at {fp['pos']} {fp['rotation']} {fp['side']}"
        elif name == "reference_text":
            text, was = new_items["footprints"][uid]["reference_text"], old_items["footprints"][uid]["reference_text"]
            layer = motions[uid].layer(was["layer"]) if uid in motions else was["layer"]
            if not (_close(text["pos"], op["pos"]) and _angle(text["rotation"], op["rotation"], TEXT_ROTATION)
                    and text["layer"] == layer):
                yield p, f"reference text is at {text['pos']} {text['rotation']} {text['layer']}"
        elif name in ("rule_area_translate", "rule_area_replace"):
            if name == "rule_area_translate":
                dx, dy = (_nm(v, p + "/offset") / 1e6 for v in op["offset"])

                def moved(ring):
                    return [[round(px + dx, 6), round(py + dy, 6)] for px, py in ring]
                expected = [{"outer": moved(poly["outer"]), "holes": [moved(h) for h in poly["holes"]]}
                            for poly in old_items["zones"][uid]["outline"]]
            else:
                expected = op["outline"]
            if _Compare(2 * NM).polygons(expected, new_items["zones"][uid]["outline"]) is None:
                yield p, "rule area outline is not the requested one"
        elif name in ("pad_net", "track_net"):
            item = new_items["pads" if name == "pad_net" else "tracks"][uid]
            if item["net"] != op["net"]:
                yield p + "/net", f"net is {item['net']!r}"
        elif name in ("add_segment", "add_via"):
            if generated[i] is None or generated[i].lower() not in new_items[
                    "tracks" if name == "add_segment" else "vias"]:
                yield p, "added item is not on the board"


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def verify_sync_meta(before_meta: dict, after_meta: dict, delta: dict, generated_entries: list, *,
                     stored_ids: set | None = None) -> tuple[list, list]:
    """Independently verify footprint value/fields/flags/sheet/instantiation and untouched pad/field invariants.

    stored_ids are the UUIDs in the source board file. KiCad gives a field without one there (an absent Datasheet or
    Description, a property of KiCad 7) a new UUID on every load, so only its text and visibility are compared.
    Returns (metadata_changes, locked_metadata_changes).
    """
    before_fps = {f["id"].lower(): f for f in before_meta.get("footprints", [])}
    after_fps = {f["id"].lower(): f for f in after_meta.get("footprints", [])}
    ops = delta["operations"]
    val_ops = {op["id"].lower(): op for op in ops if op["op"] == "footprint_value"}
    flag_ops = {op["id"].lower(): op for op in ops if op["op"] == "footprint_flags"}
    field_ops = {op["id"].lower(): (i, op) for i, op in enumerate(ops) if op["op"] == "footprint_fields"}
    meta_ops = {op["id"].lower(): op for op in ops if op["op"] in ("footprint_meta", "footprint_link")}
    fpid_ops = {op["id"].lower(): op for op in ops if op["op"] == "footprint_fpid"}
    pad_net_ops = {op["id"].lower(): op["net"] for op in ops if op["op"] == "pad_net"}
    inst_ops = {}
    for i, op in enumerate(ops):
        if op["op"] == "instantiate_footprint":
            entry = generated_entries[i]
            if not entry or not entry.get("id"):
                raise BuildError(f"/operations/{i}", "instantiate_footprint did not return a footprint UUID")
            inst_ops[entry["id"].lower()] = (i, op, entry)

    metadata_changes = []
    locked_metadata_changes = []

    for uid, old_fp in before_fps.items():
        if uid not in after_fps:
            raise BuildError(f"/sync_meta/footprints/{uid}", "existing footprint disappeared during edit")
        new_fp = after_fps[uid]
        for key in ("id", "ref", "is_net_tie"):
            if old_fp[key] != new_fp[key]:
                raise BuildError(f"/sync_meta/footprints/{uid}/{key}", "existing footprint identity changed")
        link = meta_ops.get(uid, {}).get("path")  # only footprint_link has one
        if link and old_fp["path"].strip("/"):
            raise BuildError(f"/sync_meta/footprints/{uid}/path", "a present schematic link is never replaced")
        if new_fp["path"] != (link or old_fp["path"]):
            raise BuildError(f"/sync_meta/footprints/{uid}/path",
                             "schematic link does not match request" if link else "existing footprint identity changed")
        touched_ops = []
        if uid in fpid_ops:
            fop = fpid_ops[uid]
            if old_fp["fpid"] != fop["from_fpid"]:
                raise BuildError(f"/sync_meta/footprints/{uid}/fpid",
                                 f"source fpid is {old_fp['fpid']!r}, expected {fop['from_fpid']!r}")
            if new_fp["fpid"] != fop["fpid"]:
                raise BuildError(f"/sync_meta/footprints/{uid}/fpid",
                                 f"fpid is {new_fp['fpid']!r}, expected {fop['fpid']!r}")
            if old_fp["fpid"] != new_fp["fpid"]:
                touched_ops.append("footprint_fpid")
        elif old_fp["fpid"] != new_fp["fpid"]:
            raise BuildError(f"/sync_meta/footprints/{uid}/fpid", "existing footprint identity changed")
        expected_val = val_ops[uid]["value"] if uid in val_ops else old_fp["value"]
        if new_fp["value"] != expected_val:
            raise BuildError(f"/sync_meta/footprints/{uid}/value", f"value is {new_fp['value']!r}, expected {expected_val!r}")
        if uid in val_ops and old_fp["value"] != new_fp["value"]:
            touched_ops.append("footprint_value")
        expected_sheetname = meta_ops[uid]["sheetname"] if uid in meta_ops else old_fp.get("sheetname", "")
        expected_sheetfile = meta_ops[uid]["sheetfile"] if uid in meta_ops else old_fp.get("sheetfile", "")
        if new_fp.get("sheetname", "") != expected_sheetname:
            raise BuildError(f"/sync_meta/footprints/{uid}/sheetname", "footprint sheetname mismatch")
        if new_fp.get("sheetfile", "") != expected_sheetfile:
            raise BuildError(f"/sync_meta/footprints/{uid}/sheetfile", "footprint sheetfile mismatch")
        if uid in meta_ops and any(old_fp.get(key, "") != new_fp.get(key, "")
                                   for key in ("path", "sheetname", "sheetfile")):
            touched_ops.append(meta_ops[uid]["op"])
        flag_updates = flag_ops[uid]["flags"] if uid in flag_ops else {}
        flag_changed = False
        for fkey in ("dnp", "exclude_from_bom", "exclude_from_pos_files", "board_only"):
            expected_flag = bool(flag_updates[fkey]) if fkey in flag_updates else old_fp[fkey]
            if new_fp[fkey] != expected_flag:
                raise BuildError(f"/sync_meta/footprints/{uid}/{fkey}", "footprint flag does not match request")
            if old_fp[fkey] != new_fp[fkey]:
                flag_changed = True
        if flag_changed:
            touched_ops.append("footprint_flags")
        old_fields, new_fields = old_fp["fields"], new_fp["fields"]
        if stored_ids is not None:
            new_fields = {fk: {**f, "id": old_fields[fk]["id"]}
                          if fk in old_fields and old_fields[fk]["id"].lower() not in stored_ids else f
                          for fk, f in new_fields.items()}
        if uid in field_ops:
            op_idx, fop = field_ops[uid]
            created_ids = (generated_entries[op_idx] or {}).get("field_ids", {})
            set_map, rem_set = fop["set"], set(fop["remove"])
            for fk in rem_set:
                if fk in new_fields:
                    raise BuildError(f"/sync_meta/footprints/{uid}/fields/{fk}", "removed field still present")
            for fk, fv in set_map.items():
                if fk not in new_fields or new_fields[fk]["text"] != fv:
                    raise BuildError(f"/sync_meta/footprints/{uid}/fields/{fk}", "field value does not match request")
                if fk in old_fields:
                    if (new_fields[fk]["id"] != old_fields[fk]["id"]
                            or new_fields[fk]["visible"] != old_fields[fk]["visible"]):
                        raise BuildError(f"/sync_meta/footprints/{uid}/fields/{fk}",
                                         "existing field UUID or visibility changed")
                else:
                    if new_fields[fk]["visible"] is not False:
                        raise BuildError(f"/sync_meta/footprints/{uid}/fields/{fk}", "new user field must stay hidden")
                    if fk in created_ids and new_fields[fk]["id"].lower() != created_ids[fk].lower():
                        raise BuildError(f"/sync_meta/footprints/{uid}/fields/{fk}", "new field UUID mismatch")
            untouched_keys = (set(old_fields) | set(new_fields)) - set(set_map) - rem_set
            for fk in sorted(untouched_keys):
                if old_fields.get(fk) != new_fields.get(fk):
                    raise BuildError(f"/sync_meta/footprints/{uid}/fields/{fk}", "untouched field changed")
            if old_fields != new_fields:
                touched_ops.append("footprint_fields")
        else:
            if old_fields != new_fields:
                changed = sorted(fk for fk in set(old_fields) | set(new_fields)
                                 if old_fields.get(fk) != new_fields.get(fk))
                raise BuildError(f"/sync_meta/footprints/{uid}/fields",
                                 f"fields {changed} of {old_fp['ref']} changed without a footprint_fields operation")
        if touched_ops:
            is_locked = bool(old_fp.get("locked") or new_fp.get("locked"))
            metadata_changes.append({"id": new_fp["id"], "ref": new_fp["ref"], "ops": touched_ops, "locked": is_locked})
            if is_locked:
                locked_metadata_changes.append(new_fp["id"])
        old_pads = {p["id"].lower(): p for p in old_fp["pads"]}
        new_pads = {p["id"].lower(): p for p in new_fp["pads"]}
        if set(old_pads) != set(new_pads):
            raise BuildError(f"/sync_meta/footprints/{uid}/pads", "existing footprint pad UUID set changed")
        for puid, opad in old_pads.items():
            npad = new_pads[puid]
            for pk in ("id", "number", "geometry", "clearance"):
                if opad[pk] != npad[pk]:
                    raise BuildError(f"/sync_meta/footprints/{uid}/pads/{puid}/{pk}",
                                     "existing pad shape, clearance or identity changed")
            expected_net = pad_net_ops.get(puid, opad["net"])
            if npad["net"] != expected_net:
                raise BuildError(f"/sync_meta/footprints/{uid}/pads/{puid}/net", "pad net mismatch in sync meta")

    for uid, new_fp in after_fps.items():
        if uid in before_fps:
            continue
        if uid not in inst_ops:
            raise BuildError(f"/sync_meta/footprints/{uid}", "unexpected footprint added without instantiate_footprint")
        _idx, op, entry = inst_ops[uid]
        item = op["item"]
        for key in ("ref", "value", "fpid", "path"):
            if new_fp[key] != item[key]:
                raise BuildError(f"/sync_meta/footprints/{uid}/{key}",
                                 f"instantiated footprint {key} is {new_fp[key]!r}, expected {item[key]!r}")
        if "sheetname" in item and new_fp.get("sheetname", "") != item["sheetname"]:
            raise BuildError(f"/sync_meta/footprints/{uid}/sheetname", "instantiated footprint sheetname mismatch")
        if "sheetfile" in item and new_fp.get("sheetfile", "") != item["sheetfile"]:
            raise BuildError(f"/sync_meta/footprints/{uid}/sheetfile", "instantiated footprint sheetfile mismatch")
        for fkey in ("dnp", "exclude_from_bom", "exclude_from_pos_files", "board_only"):
            if new_fp[fkey] != bool(item["flags"][fkey]):
                raise BuildError(f"/sync_meta/footprints/{uid}/{fkey}", "instantiated footprint flag mismatch")
        for fk, fv in item["fields"].items():
            if fk not in new_fp["fields"] or new_fp["fields"][fk]["text"] != fv:
                raise BuildError(f"/sync_meta/footprints/{uid}/fields/{fk}", "instantiated footprint field mismatch")
        actual_pad_ids = {p["id"].lower() for p in new_fp["pads"]}
        expected_pad_ids = {p.lower() for p in entry.get("pad_ids", [])}
        if actual_pad_ids != expected_pad_ids:
            raise BuildError(f"/sync_meta/footprints/{uid}/pads", "instantiated footprint pad UUID set mismatch")
        pad_nc_nets = item.get("pad_nc_nets") or {}
        pad_pins = item.get("pad_pins") or {}
        seen_pad_nums = set()
        actual_nc_by_num: dict[str, list[str]] = {}
        for pad in new_fp["pads"]:
            num = pad["number"]
            seen_pad_nums.add(num)
            if num in pad_nc_nets:
                actual_nc_by_num.setdefault(num, []).append(pad["net"])
            elif num in item["pad_nets"] and pad["net"] != item["pad_nets"][num]:
                raise BuildError(f"/sync_meta/footprints/{uid}/pads/{pad['id']}/net", "instantiated pad net mismatch")
            if num in pad_pins:
                if pad.get("pinfunction", "") != pad_pins[num]["function"]:
                    raise BuildError(f"/sync_meta/footprints/{uid}/pads/{pad['id']}/pinfunction",
                                     "instantiated pad pinfunction mismatch")
                if pad.get("pintype", "") != pad_pins[num]["type"]:
                    raise BuildError(f"/sync_meta/footprints/{uid}/pads/{pad['id']}/pintype",
                                     "instantiated pad pintype mismatch")
        for req_num in sorted(set(item["pad_nets"]) | set(pad_nc_nets)):
            if req_num not in seen_pad_nums:
                raise BuildError(f"/sync_meta/footprints/{uid}/pads",
                                 f"requested pin {req_num!r} has no matching pad on instantiated footprint")
        for num, expected_list in pad_nc_nets.items():
            if sorted(actual_nc_by_num.get(num, [])) != sorted(expected_list):
                raise BuildError(f"/sync_meta/footprints/{uid}/pads",
                                 f"instantiated duplicate NC pad nets for pin {num!r} do not match request")
    return metadata_changes, locked_metadata_changes


def _payload(before, changes, generated, critical) -> dict:
    def touches(change, test):
        return any(s is not None and test(s) for s in (change["before"], change["after"]))
    return {"provenance": copy.deepcopy(before["provenance"]), "changes": changes,
            "generated_ids": [uid for uid in generated if uid],
            "locked_changes": [c["id"] for c in changes if touches(c, lambda s: s["locked"])],
            "critical_net_changes": [c["id"] for c in changes if touches(c, lambda s: s.get("net") in critical)]}


def _check_backend(res, name: str, log: Path) -> None:
    if res.returncode:
        detail = "\n".join(ln for ln in res.stderr.splitlines()
                           if ln.strip() and not ln.startswith("Adding duplicate image handler"))[-800:]
        raise BuildError("/execution", f"KiCad {name} {'timed out' if res.returncode == 124 else f'exited {res.returncode}'}: "
                                       f"{detail} (log: {log})")


def _backend_call(call, temp: Path, name: str, timeout):
    """Run a `KiCadBackend` operation with isolated temp/log under `temp` and operation-deadline clamping."""
    if operation := operation_context.current():
        timeout = operation.allowance(timeout)
    scratch = temp / f"{name}-tmp"
    scratch.mkdir()
    log = temp / f"{name}.log"
    res = call(cwd=temp, timeout=timeout, log=log,
               env={"TEMP": str(scratch), "TMP": str(scratch), "TMPDIR": str(scratch)})
    _check_backend(res, name, log)
    return res


def _new_parity(run, label: str, temp: Path, links_only: bool) -> list:
    """The checked copy's schematic parity diagnostics that work's lack, or with links_only those that the DRC
    "parity-base" of the board without the links lacks, matched by pcb_drc_diff's identity (status, severity,
    type and item UUIDs, as often as each occurs). Work's DRC runs afresh into the build's tmp/:
    reports/drc-work.raw.json may describe another state of work. Reports that cannot be matched so refuse the
    build."""
    if not links_only:
        board_lib.run_drc(run.project_files("work")["pcb"], temp, "parity-base")
    reports = []
    for raw in (temp / "drc-parity-base.raw.json", run.reports / f"edit-{label}" / "drc-candidate.raw.json"):
        try:
            loaded = core.read_json(raw)
        except ValueError as exc:
            raise BuildError("/drc/schematic_parity", f"unreadable DRC report {raw}: {exc}") from None
        if not isinstance(loaded, dict):
            raise BuildError("/drc/schematic_parity", f"no DRC report at {raw}")
        reports.append({**loaded, "violations": [], "unconnected_items": []})  # parity alone is matched here
    diff = drc_diff(*reports)
    if diff["completeness"] != "complete":
        raise BuildError("/drc/schematic_parity", "parity diagnostics cannot be matched by identity: "
                         + "; ".join(f"{e['path']}: {e['reason']}" for e in diff["errors"]))
    return [e for e in diff["data"]["added"] if e["category"] == "schematic_parity"]


def _files(folder: Path):
    """(folders, {path: bytes}) below `folder`, relative to it, for the undo to put back; None without it.
    Plain folders and files only: a link or junction inside could not be put back as it was."""
    if not os.path.lexists(folder):
        return None
    folders, files, pending = [], {}, [folder]
    while pending:
        current = pending.pop()
        if core.is_link(current) or not current.is_dir():
            raise BuildError("/reports", f"{current} is not a plain folder; the check's reports could not be undone")
        for entry in sorted(current.iterdir()):
            rel = entry.relative_to(folder).as_posix()
            if core.is_link(entry):
                raise BuildError("/reports", f"{entry} is a link or junction; the check's reports could not be undone")
            if entry.is_dir():
                folders.append(rel)
                pending.append(entry)
            else:
                files[rel] = entry.read_bytes()
    return folders, files


def _put_back(folder: Path, saved, root: Path) -> None:
    """Make `folder` hold exactly what _files saved again; absent when it was."""
    if os.path.lexists(folder):
        core.remove_tree(folder, root)
    if saved is not None:
        folders, files = saved
        folder.mkdir()
        for rel in folders:
            (folder / rel).mkdir(parents=True, exist_ok=True)
        for rel, data in files.items():
            core.write_bytes(folder / rel, data)


def _tool_version() -> str:
    from .kicad_backend import get_backend
    return "; ".join(
        [MODEL_VERSION]
        + [f"{p.name} sha256={core.sha256_file(p)}" for p in
           (DELTA_OPS, core.OPS, core.OPS.with_name("pcb_geometry_ops.py"))]
        + [get_backend().provenance_tag()]
    )


def _record(run, root: Path, delta: dict, result: dict) -> Path:
    records = root / RECORDS
    pcb_io._safe(run, records, folder=True)
    records.mkdir(exist_ok=True)
    number = 1 + max((int(e.name) for e in records.iterdir() if e.name.isdigit()), default=0)
    target = records / f"{number:03d}"
    pcb_io._safe(run, target, folder=True)
    target.mkdir()
    try:
        core.write_json(target / "delta.json", delta)
        core.write_json(target / "result.json", result)
    except BaseException:
        core.remove_tree(target, run.path)
        raise
    return target


def _validate_extracted(data: dict, *, allow_missing_outline: bool = False) -> dict:
    if not allow_missing_outline:
        return validate_geometry(data)
    validate_geometry(data, required_kinds=())
    for i, item in enumerate(data["unsupported"]):
        if item["kind"] != "outline":
            raise ContractError(f"/unsupported/{i}", "unsupported required geometry: " + item["reason"])
    return data


def extract_source(run, board: Path, hashes: dict, temp: Path, timeout, *, fills: str = "saved",
                   allow_missing_outline: bool = False):
    """Copy `board` (whose input hashes are `hashes`) with its sidecars into temp/input/ and extract its
    complete canonical geometry there (TOLERANCE; `fills` as P2). Returns (copied board, geometry file,
    geometry); unsupported items, a failed extraction or other hashes raise."""
    inputs = temp / "input"
    inputs.mkdir()
    source_board = inputs / board.name
    for role, suffix in (("board", ".kicad_pcb"), ("project", ".kicad_pro"), ("rules", ".kicad_dru")):
        if hashes[role] is not None:
            core.copy_file(board.with_suffix(suffix), source_board.with_suffix(suffix))
    pcb_io.check_input_hashes(run, source_board, hashes)
    from .kicad_backend import get_backend
    request, source_path = temp / "extract-request.json", temp / "source.json"
    core.write_json(request, {"input_hashes": hashes, "fills": fills, "tolerance": TOLERANCE,
                              "simulated_removals": []})
    _backend_call(lambda **kw: get_backend().extract_geometry(source_board, request, source_path, **kw),
                  temp, "extract", timeout)
    before = _validate_extracted(core.read_json(source_path), allow_missing_outline=allow_missing_outline)
    if before["provenance"]["input_hashes"] != hashes:
        raise BuildError("/provenance/input_hashes", "extractor returned different input hashes")
    return source_board, source_path, before


def apply_and_verify(run, source_board: Path, source_path: Path, before: dict, delta: dict, order: list,
                     out_board: Path, temp: Path, timeout, *, allow_missing_outline: bool = False,
                     meta_out_summary: dict | None = None):
    """Execute a delta check_delta accepted (operations in its `order`) on extract_source's copy into the new
    board `out_board` (beside it a copy of the project and rules), reload and extract it, and check that
    exactly the requested items changed (verify_changes). Returns (after geometry, out_board's input hashes,
    the delta result payload). Raises BuildError; writes only below `temp`."""
    patch, addition_ids = None, None
    if delta.get("schema") == PATCH_SCHEMA:
        from .pcb_patch import compile_delta
        patch = delta
        compiled = compile_delta(patch, before)
        delta, order, addition_ids = compiled.delta, compiled.order, compiled.addition_ids
    hashes = before["provenance"]["input_hashes"]
    executed = dict(delta, operations=[delta["operations"][i] for i in order])
    out_board.parent.mkdir()
    for role, suffix in (("project", ".kicad_pro"), ("rules", ".kicad_dru")):
        if hashes[role] is not None:
            core.copy_file(source_board.with_suffix(suffix), out_board.with_suffix(suffix))
    apply_request, after_path, applied = temp / "apply-request.json", temp / "after.json", temp / "applied.json"
    needs_sync_meta = any(op["op"] in _SYNC_META_OPS for op in delta["operations"])
    before_meta = None
    after_meta_path = temp / "after-sync-meta.json" if needs_sync_meta else None
    from .kicad_backend import get_backend
    if needs_sync_meta:
        before_meta_path = temp / "before-sync-meta.json"
        _backend_call(lambda **kw: get_backend().sync_meta(source_board, before_meta_path, timeout=kw["timeout"]),
                      temp, "sync-meta-before", timeout)
        before_meta = core.read_json(before_meta_path)
    request = {"input_hashes": hashes, "delta": executed}
    if allow_missing_outline:
        request["allow_missing_outline"] = True
    if addition_ids is not None:
        request["addition_ids"] = {str(i): addition_ids[j] for i, j in enumerate(order) if addition_ids[j]}
    core.write_json(apply_request, request)
    _backend_call(lambda **kw: get_backend().apply_delta(
        source_board, source_path, apply_request, out_board, after_path, applied,
        meta_out=after_meta_path, **kw),
        temp, "apply", timeout)
    pcb_io.check_input_hashes(run, source_board, hashes)
    after = _validate_extracted(core.read_json(after_path), allow_missing_outline=allow_missing_outline)
    out_hashes = pcb_io.input_hashes(run, out_board)
    if (after["provenance"]["input_hashes"] != out_hashes
            or (out_hashes["project"], out_hashes["rules"]) != (hashes["project"], hashes["rules"])):
        raise BuildError("/provenance/input_hashes", "the result geometry is not that of the saved board")
    generated = [None] * len(order)
    generated_entries = [None] * len(order)
    for entry in core.read_json(applied)["generated"]:
        orig_idx = order[entry["op"]]
        generated[orig_idx] = entry.get("id")
        generated_entries[orig_idx] = entry
    has_instantiate = any(op["op"] == "instantiate_footprint" for op in delta["operations"])
    try:
        if has_instantiate:
            changes = verify_changes(before, after, delta, generated, generated_entries=generated_entries)
        else:
            changes = verify_changes(before, after, delta, generated)
    except BuildError as exc:
        exc.rejection = Rejection(before, after, delta, order, generated, generated_entries, patch is not None)
        raise
    if needs_sync_meta:
        after_meta = core.read_json(after_meta_path)
        meta_changes, locked_meta = verify_sync_meta(
            before_meta, after_meta, delta, generated_entries,
            stored_ids=set(_UUID.findall(source_board.read_text(encoding="utf-8", errors="replace").lower())))
        if meta_out_summary is not None:
            meta_out_summary["metadata_changes"] = meta_changes
            meta_out_summary["locked_metadata_changes"] = locked_meta
    if patch is not None:
        from .pcb_patch import verify_replay
        if generated != addition_ids:
            raise BuildError("/generated_ids", "saved addition identities differ from the exported patch")
        verify_replay(patch, before, after)
    generated_geom_ids = [c["id"] for c in changes if c["before"] is None]
    payload = validate_delta_result(_payload(before, changes, generated_geom_ids, critical_set(run)),
                                    before["provenance"])
    return after, out_hashes, payload


def _explain(run, error: BuildError, temp: Path, operation) -> None:
    """Attach the diagnosis of a rejected edit to `error` as notes and to the operation's failed stage.

    Runs after the undo, on geometry in memory. Its own failure, an exit or interrupt included, is one more note:
    `error` stays the outcome and is raised right after."""
    try:
        from .pcb_build_diag import diagnose
        path, lines = diagnose(run, error, timeout_s=operation.allowance(DIAGNOSIS_S))
        for line in lines:
            error.add_note(line)
        operation.end("failed", artifacts=[operation.artifact(path)])
    except BaseException as exc:
        error.add_note(f"the diagnosis of the rejected edit failed ({type(exc).__name__}: {exc})")
    error.add_note(f"build files kept in {temp}")


def build(run, label: str, delta: dict, *, continue_edit: bool = False, timeout: float = 600,
          sync_mode: bool = False, allow_missing_outline: bool = False,
          pre_publish_check=None, strict: bool = False) -> Build:
    """Build with per-process limits; an enclosing job may additionally impose an overall deadline.
    strict: check the copy as `kai edit --check --strict` does."""
    with operation_context.operation_scope(run.path, "pcb.sync" if sync_mode else "pcb.build") as (operation, owner):
        built = _build(run, label, delta, continue_edit=continue_edit, timeout=timeout,
                       operation=operation, own_operation=owner, sync_mode=sync_mode,
                       allow_missing_outline=allow_missing_outline,
                       pre_publish_check=pre_publish_check, strict=strict)
        if owner:
            operation.finish(result={"record": operation.artifact(built.record / "result.json")})
        return built


def refuse_existing_copy(run, label: str) -> None:
    root = edit._edit_root(run, label)
    if os.path.lexists(root):
        core.die(f"edit copy already exists: {root}; continue it, use a new label, or discard it with "
                 f"`kai edit {run.path.name} {label} --prepare --force`")


def _build(run, label: str, delta: dict, *, continue_edit: bool, timeout: float, operation,
           own_operation: bool, sync_mode: bool = False, allow_missing_outline: bool = False,
           pre_publish_check=None, strict: bool = False) -> Build:
    """Apply a validated delta to the scratch edit copy `label` and check it (module docstring, steps 1-6).

    continue_edit applies it to the existing unapplied copy instead of preparing one from work/; timeout
    bounds each KiCad process. Raises ContractError/PCBIOError for an invalid or stale delta or an unsafe
    path, BuildError when execution or its verification fails or the build is refused (all undone), and
    SystemExit (kai's die) for refusals of the edit flow itself (applied label, existing or stale copy,
    linked edit folder). Any other exception during steps 3-6 is undone and re-raised as it is.
    """
    started = time.monotonic()
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < math.inf:
        raise ContractError("/timeout", "expected finite positive seconds")
    if run.kind != "project":
        raise pcb_io.PCBIOError("/run", "PCB commands require a project run")
    pcb_io._label(label)
    root = edit._edit_root(run, label)
    edit._refuse_applied(run, label)
    rels = run.meta["copied_dirs"]
    if any(Path(d).parts[0].casefold() == RECORDS.casefold() for d in rels):
        raise pcb_io.PCBIOError("/run", f"a copied project folder is named {RECORDS}; build records cannot be kept")
    if continue_edit:
        board = pcb_io.resolve_board(run, f"edit:{label}")
        marker = core.read_json(root / edit.EDIT_MARKER)
        if not marker:
            core.die(f"no prepared edit copy at {root} (kai edit {run.path.name} {label} --prepare)")
        stale = edit._work_changes_since_prepare(
            marker["base_sha256"], edit.tree_hashes(edit.tree_files(run.tree("work"), rels)))
        if stale:
            core.die(f"work/ changed since this copy was prepared {stale}; " + edit._stale_hint(run, label))
    else:
        refuse_existing_copy(run, label)
        board = pcb_io.resolve_board(run, "work")
    if not isinstance(delta, dict):
        raise ContractError("", "expected a kai.pcb-delta/1 object")
    hashes = pcb_io.check_input_hashes(run, board, delta.get("input_hashes"))

    temp = pcb_io.allocate_temp(run, "pcb-build")
    if own_operation:
        # Invalid deltas still write only tmp/; extraction interruptions retain their receipt there.
        operation.relocate(temp / "operation")
    operation.begin("extraction", per_stage_timeout_s=timeout)
    source_board, source_path, before = extract_source(
        run, board, hashes, temp, timeout, allow_missing_outline=allow_missing_outline)
    order = check_delta(delta, before, input_hashes=hashes, allow_missing_outline=allow_missing_outline)
    operation.end(artifacts=[operation.artifact(source_board), operation.artifact(source_path)],
                  input_hashes=hashes)
    if own_operation:
        operation.relocate(run.path / "scratch" / "operations" / operation.identity)

    report, nested = run.reports / f"edit-{label}.json", run.reports / f"edit-{label}"
    # What the undo restores is kept in memory: tmp/ goes once the check passed.
    state = {"prepared": False, "replaced": False, "checked": False, "prior_board": None, "prior_report": None,
             "prior_nested": None, "record": None}
    out_board = temp / "output" / board.name
    copy_board = out_hashes = None
    meta_summary: dict = {"metadata_changes": [], "locked_metadata_changes": []}
    try:
        operation.begin("apply", per_stage_timeout_s=timeout)
        if not continue_edit:
            if os.path.lexists(root):
                core.die(f"edit copy appeared during the build: {root}")
            state["prepared"] = True  # the copy folder is this build's own from here on (callers hold the run lock)
            edit.edit_prepare(run, label)
        copy_board = pcb_io.resolve_board(run, f"edit:{label}", expected_hashes=hashes)
        if allow_missing_outline or any(op["op"] in _SYNC_META_OPS for op in delta.get("operations", ())):
            after, out_hashes, payload = apply_and_verify(
                run, source_board, source_path, before, delta, order, out_board, temp, timeout,
                allow_missing_outline=allow_missing_outline, meta_out_summary=meta_summary)
        else:
            after, out_hashes, payload = apply_and_verify(
                run, source_board, source_path, before, delta, order, out_board, temp, timeout)
        applied_raw = core.read_json(temp / "applied.json") or {}
        applied_entries = applied_raw.get("generated")
        operation.end(artifacts=[operation.artifact(out_board), operation.artifact(temp / "after.json")],
                      output_hashes=out_hashes)

        links_only = {op["op"] for op in delta.get("operations", ())} == {"footprint_link"}
        if links_only:
            board_lib.run_drc(copy_board, temp, "parity-base")  # while it is the board without the links

        # Replace only the copy's PCB, and only while the copy and work/ are as validated and prepared.
        operation.begin("copy_publication")
        if pre_publish_check is not None:
            pre_publish_check()
        pcb_io.check_input_hashes(run, copy_board, hashes)
        marker = core.read_json(root / edit.EDIT_MARKER)
        if stale := edit._work_changes_since_prepare(
                marker["base_sha256"], edit.tree_hashes(edit.tree_files(run.tree("work"), rels))):
            raise BuildError("/work", f"work/ changed during the build: {stale}")
        if continue_edit:
            state["prior_board"] = source_board.read_bytes()  # the copy's PCB, as hashed
        state["prior_report"] = report.read_bytes() if report.is_file() else None
        state["prior_nested"] = _files(nested)
        _atomic_copy(out_board, copy_board)
        state["replaced"] = True
        if pcb_io.input_hashes(run, copy_board) != out_hashes:
            raise BuildError("/copy", "the edit copy differs from the verified board after replacement")
        operation.end(artifacts=[operation.artifact(copy_board)], output_hashes=out_hashes)
        operation.begin("verification")
        state["checked"] = True
        rep = edit.edit_check(run, label, **({"strict": True} if strict else {}))
        drc = rep.get("drc") or {}
        if delta.get("schema") == PATCH_SCHEMA:
            from .pcb_patch import compile_delta
            operations = compile_delta(delta, before).delta["operations"]
        else:
            operations = delta["operations"]
        pad_nets = any(op["op"] == "pad_net" for op in operations)
        sync_ops = any(op["op"] in _SYNC_META_OPS for op in operations)
        if pad_nets or sync_mode or sync_ops:
            if "copy" not in drc:
                blocking = (rep.get("acceptance") or {}).get("blocking") or []
                reason = blocking[0] if blocking else "edit check did not produce copy DRC evidence"
                raise BuildError("/drc/schematic_parity", reason)
            if new := _new_parity(run, label, temp, links_only):
                if sync_mode:
                    raise BuildError("/drc/schematic_parity",
                                     "sync introduced new schematic parity diagnostics that work does not have ("
                                     + "; ".join(f"{e['type']} {e['severity']} on {e['item_uuids']}" for e in new) + ")")
                raise BuildError("/drc/schematic_parity", "the copy has schematic parity diagnostics work does not have ("
                                 + "; ".join(f"{e['type']} {e['severity']} on {e['item_uuids']}" for e in new)
                                 + "): a pad-net change is board-only (no schematic or firmware change) and its parity "
                                   "failures cannot be dismissed; change the schematic in the copy first, or after a "
                                   "corrected reference all automatic nets of that part in one delta")
        warnings = []
        if pad_nets and not sync_mode:
            warnings.append("pad-net changes are board-only: no schematic or firmware change was made")
        if payload["locked_changes"]:
            warnings.append(f"locked items changed: {len(payload['locked_changes'])}")
        if meta_summary["locked_metadata_changes"]:
            warnings.append(f"locked footprint metadata changed: {len(meta_summary['locked_metadata_changes'])}")
        if payload["critical_net_changes"]:
            warnings.append(_critical_warning(payload))
        if dropped := sorted(set(before["nets"]) - set(after["nets"])):
            warnings.append(f"nets without items after the edit, not kept by KiCad: {dropped}")
        if rep["acceptance"]["blocking"]:
            warnings.append("the acceptance gate blocks this copy (kai edit --apply refuses it): "
                            + "; ".join(rep["acceptance"]["blocking"]))
        if regressions := drc.get("regressions"):
            warnings.append("DRC regressions against work/ (kai edit --apply records them with the approval): "
                            + "; ".join(regressions))
        checked_hashes = pcb_io.input_hashes(run, copy_board)
        if checked_hashes != out_hashes:
            raise BuildError("/copy", "the checked edit copy differs from the verified board")
        if pre_publish_check is not None:
            pre_publish_check()
        blocking = rep["acceptance"]["blocking"]
        operation.outcomes = {
            "execution": "completed",
            "checks": {"completed": True, "blocking": blocking, "regressions": drc.get("regressions", []),
                       "checked_hashes": checked_hashes},
            "adoption": {"status": "blocked" if blocking else (
                "regression_approval_required" if drc.get("regressions") else "approval_required"),
                         "eligible_without_approval": False}}
        operation.end(checked_hashes=checked_hashes, outcomes=operation.outcomes,
                      artifacts=[operation.artifact(copy_board)] + (
                          [operation.artifact(report)] if report.is_file() else []))
        operation.begin("publication")
        try:
            core.remove_tree(temp, run.path)
        except Exception as exc:  # the copy is verified and checked: a leftover tmp/ folder never undoes it
            warnings.append(f"temporary files were not removed ({type(exc).__name__}: {exc}); remove {temp} by hand")
        result = result_envelope(
            schema_version=delta["schema"], model_version=MODEL_VERSION, tool_version=_tool_version(),
            input_hashes={**hashes, "delta": hashlib.sha256(json.dumps(
                delta, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()},
            parameters={"label": label, "board": f"edit:{label}" if continue_edit else "work",
                        "continue": continue_edit, "strict": strict, "fills": "saved", "tolerance": TOLERANCE,
                        "execution_order": order, "timeout": timeout,
                        "timeout_scope": "per_process", "operation": operation.reference(),
                        "outcomes": operation.outcomes},
            elapsed_s=time.monotonic() - started, data=payload, warnings=warnings, delta_source=before["provenance"])
        record = state["record"] = _record(run, root, delta, result)
        operation.end(artifacts=[operation.artifact(record / "result.json"),
                                 operation.artifact(record / "delta.json"),
                                 operation.artifact(copy_board)], checked_hashes=checked_hashes)
    except BaseException as exc:
        try:
            if state["prepared"]:
                if os.path.lexists(root):
                    core.remove_tree(root, run.path)
            elif state["replaced"]:
                if core.sha256_file(copy_board) != out_hashes["board"]:
                    raise BuildError("/copy", "the copy changed after replacement; it is left as it is")
                core.write_bytes(copy_board, state["prior_board"])
            if state["checked"]:
                if state["prior_report"] is None:
                    if report.is_file():
                        core.remove_file(report)
                else:
                    core.write_bytes(report, state["prior_report"])
                _put_back(nested, state["prior_nested"], run.path)
            if not state["prepared"] and state["record"] is not None:
                core.remove_tree(state["record"], run.path)
        except BaseException as undo:
            kept = f"; files kept in {temp}" if os.path.lexists(temp) else ""
            raise BuildError("/rollback", f"build failed ({type(exc).__name__}: {exc}) and undoing it failed "
                                          f"({type(undo).__name__}: {undo}){kept}") from exc
        if isinstance(exc, BuildError) and exc.rejection is not None:
            _explain(run, exc, temp, operation)
        raise
    return Build(result=result, source=before, record=record, edit_report=rep, applied_entries=applied_entries,
                 metadata_changes=meta_summary["metadata_changes"],
                 locked_metadata_changes=meta_summary["locked_metadata_changes"])
