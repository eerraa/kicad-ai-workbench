"""Semantic, diagnostic difference of two canonical PCB geometries.

Public API (CLI wiring belongs to P10):
  diff(base, new, *, base_fills, new_fills, nets=None, detail=None) -> P1 result envelope
  changed_copper(result) -> changed-copper selection for P5/P6 (contract at the end)
  track_length(track) -> true segment or arc length in mm (never the arc chord)

Inputs are canonical kai.pcb-geometry/1 dicts, complete successful P2 result
envelopes, JSON paths of either, or pcb_snapshot.Snapshot objects. Both are
validated with every unsupported item refused (validate_geometry's default):
unsupported or incomplete input gives completeness "incomplete", any other
invalid or incomparable input "error"; neither has ok=true or data. Invalid
caller parameters raise ContractError before any input is read.

Equal terms: both inputs must record the same extraction tolerance, KiCad
version and board frame, otherwise the comparison is refused. The tolerance
is the recorded provenance tolerance, never a parameter or a default.

Fill states: base_fills and new_fills are required, each "saved" or
"refilled" (the saved-versus-refilled pair of one "both" snapshot is
base_fills="saved", new_fills="refilled"). Zones use fills[state]; pads and
vias use copper_by_fill[state], or plain copper only when the geometry was
extracted in that single state (fill_mode "saved" or "refill"). An
unavailable state is refused, never replaced by another.

Comparison rules:
- KiCad-stored scalars (nets, layers, kinds, positions, endpoints, arc mids,
  widths, diameters, drills, rotations, rules, owners, locks, groups) are
  integer-nanometre values and compare exactly.
- Polygons (pad/via copper, zone outlines and fills, copper graphics,
  courtyards, board outline) are tessellated at the extraction tolerance.
  Equal canonical rings (start vertex, orientation, hole and polygon order
  normalized) are equal; otherwise two polygon sets are equal when each lies
  inside the other buffered by the tolerance (Hausdorff distance within the
  tolerance), noted "polygon_within_tolerance".
- Tracks: swapped segment endpoints are equal ("endpoint_reversal"); arcs
  are compared by their stored start/mid/end, exactly: swapped endpoints with
  the same mid are equal ("reversed_arc"), any other mid differs ("shape";
  no centre/radius tolerance, which would not bound the curve's
  displacement). Lengths are true arc lengths.
- Pad/via copper on a layer differs by "flash" when present in one state and
  empty in the other (KiCad removes unconnected layers depending on zone
  fills and connections), by "shape" when both are nonempty and differ.

Identity view (data.identity, by exact UUID within each kind):
  added / removed  UUID on one side only;
  modified         same UUID, differing aspects; net changes carry net_change;
  fill_only        same UUID, only "fill" (zone fills) or "flash" differ;
                   modified and fill_only entries carry before/after;
  equivalent       same UUID, equal only through a noted representation.
Unchanged items are only counted. Aspects: position, size, layer, net, shape,
rotation, type, drill, clearance, number, owner, rules, fill, flash, ref,
courtyard, reference_text, lock, group.

Aspects compare absolute board coordinates, so a moved item also reads "shape"
(or, once flipped, no shape at all: no layer is common). modified entries add
local, the same comparison after the item's own move, informative only:
  classification   rigid_move (the move explains every change),
                   changed_after_alignment, or unknown (no alignment is
                   defined; the other values are then null);
  frame            "footprint" (the item follows its footprint's placement) or
                   "item" (a board item, translated only);
  motion           {dx_mm, dy_mm, rotation_deg, flipped}, mirrored in y first
                   when flipped; null when a track's own shape changed;
  fields, aspects  the item fields the move leaves unexplained, and their
                   aspect names; copper displaced inside its footprint also
                   reads "shape". Fills and flashing are not part of it.

Geometry view (data.geometry, copper kinds only): two items are equivalent
copper when every GEOMETRY_ASPECT agrees (net, layers, exact scalars, the
selected fill state's pad/via copper and zone fill, zone outline and rules).
Copper is matched one-to-one, by multiplicity: a same-UUID pair that is
equivalent matches itself; then removed UUIDs are paired with equivalent
added UUIDs; then the remaining removed/added items with equivalent copper of
a same-UUID item changed in place on the other side (its old copper persists
or its new copper existed before; partner_modified: true). Pairing is greedy
in UUID order. Matched removed/added items are "reidentified" (listed in
geometry.reidentified with base_id/new_id); geometry.added/removed are the
unmatched ones. data.duplicates lists, per side, groups of equal copper under
different UUIDs (duplicate copper); added/removed entries carry duplicate_of
(other members of their side's group), and a duplicate copy without a match
on the other side is added/removed like any other copper. Footprints and
non_copper_pads (paste-only, never copper) take part only in the identity
view, with geometry null.

Filters: nets (None = all) keeps netted items whose net on either side is
listed; footprints have no net and are always kept. detail (None = all)
limits item entries, not counts or by_net, to the listed nets (footprint
entries are kept); omitted entries are counted in filters.detail_omitted.
Unknown filter nets are refused. Board-level differences are never filtered.

data.classification: "changed" (any addition, removal or modification other
than a reidentification, or a board-level difference), else "fill_only",
else "equivalent" (noted representations or reidentifications only), else
"identical". Diagnostic only: it never sets a gate, verdict or release status.

Changed-copper selection contract, kai.pcb-changed-copper/1 (P5 bends on
changed copper, P6 proximity including copper changed in place):
changed_copper(result) takes a successful diff result computed with
detail=None (refused otherwise) and returns
  {"schema", "tolerance", "fills": {"base", "new"}, "nets": filter or null,
   "added":         [{"kind", "id", "duplicate_of", "after"}],
   "removed":       [{"kind", "id", "duplicate_of", "before"}],
   "modified":      [{"kind", "id", "aspects", "before", "after"}],
   "fill_only":     [{"kind", "id", "aspects", "layers", "before", "after"}],
   "metadata_only": [{"kind", "id", "aspects"}]}
for pads, vias, tracks, zones and copper_graphics only (never
non_copper_pads), in KINDS order, then by lower-case UUID within a kind
and class. added/removed are the copper without a one-to-one match on the
other side (reidentified items excluded; an unmatched duplicate copy is
included, duplicate_of naming its equal copies). modified is same-UUID copper
changed in place with a geometry aspect other than fill/flash among its
aspects, and also a fill/flash change combined with any metadata change
(e.g. flash + lock: the identity view lists it as modified, not fill_only);
fill_only is same-UUID copper whose only differences are zone fill
or pad/via flash ("layers" lists the layers that changed); metadata_only
holds same-UUID changes that do not change copper (lock, group, owner,
number, clearance, pad rotation/anchor without a copper change). Copper
changed in place is modified + fill_only; both carry before/after geometry.
before/after are the canonical items, except that pad/via "copper" is the
selected fill state's copper and zones gain "fill", the selected fill state's
layer map (base state in before, new state in after); everything else in them
is the canonical item. Every UUID is the exact canonical UUID. The nets filter
applies to the selection as recorded in "nets".
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path

from shapely.errors import GEOSException

from .pcb_contract import (GEOMETRY_SCHEMA, RESULT_SCHEMA, ContractError,
                           validate_geometry, validate_result)
from .pcb_motion import _Polygons, local_change
from .pcb_snapshot import Snapshot


VERSION = "kai.pcb-diff/1"
SELECTION_SCHEMA = "kai.pcb-changed-copper/1"
FILL_STATES = ("saved", "refilled")
COPPER_KINDS = ("pads", "vias", "tracks", "zones", "copper_graphics")
KINDS = ("footprints",) + COPPER_KINDS + ("non_copper_pads",)
FILL_ASPECTS = frozenset({"fill", "flash"})
# Aspects that must agree for two differently identified items to be the same copper.
GEOMETRY_ASPECTS = {
    "pads": frozenset({"net", "type", "layer", "shape", "flash", "drill"}),
    "vias": frozenset({"net", "position", "size", "layer", "shape", "flash"}),
    "tracks": frozenset({"net", "layer", "size", "shape", "position"}),
    "zones": frozenset({"net", "layer", "shape", "rules", "fill"}),
    "copper_graphics": frozenset({"net", "layer", "shape"}),
}
_PAD = (("footprint", "owner"), ("number", "number"), ("net", "net"), ("pos", "position"),
        ("rotation", "rotation"), ("kind", "type"), ("plated", "type"), ("layers", "layer"),
        ("drill", "drill"), ("clearance", "clearance"), ("locked", "lock"), ("group", "group"))
_EXACT = {
    "footprints": (("ref", "ref"), ("pos", "position"), ("rotation", "rotation"), ("side", "layer"),
                   ("reference_text", "reference_text"), ("locked", "lock"), ("group", "group")),
    "pads": _PAD,
    "non_copper_pads": _PAD + (("technical_layers", "layer"),),
    "vias": (("net", "net"), ("pos", "position"), ("kind", "layer"), ("layers", "layer"),
             ("diameter", "size"), ("drill", "size"), ("locked", "lock"), ("group", "group")),
    "tracks": (("net", "net"), ("layer", "layer"), ("width", "size"), ("kind", "shape"),
               ("locked", "lock"), ("group", "group")),
    "zones": (("footprint", "owner"), ("net", "net"), ("layers", "layer"), ("rule_area", "rules"),
              ("rules", "rules"), ("locked", "lock"), ("group", "group")),
    "copper_graphics": (("footprint", "owner"), ("kind", "type"), ("layer", "layer"), ("net", "net"),
                        ("locked", "lock"), ("group", "group")),
}
# Aspect names of the shape fields _EXACT leaves to the polygon and endpoint comparisons.
_SHAPE_FIELDS = {**dict.fromkeys(("copper", "outline", "polygons", "start", "mid", "end"), "shape"),
                 "courtyards": "courtyard"}
_CLASSES = ("added", "removed", "modified", "fill_only", "equivalent")


class _Incomplete(ContractError):
    """Unsupported or incomplete input geometry."""


def _arc(track):
    """(centre, radius, signed sweep in radians) of a start/mid/end arc."""
    a, b, c = track["start"], track["mid"], track["end"]
    bx, by, cx, cy = b[0] - a[0], b[1] - a[1], c[0] - a[0], c[1] - a[1]
    cross = bx * cy - by * cx
    ux = ((bx * bx + by * by) * cy - (cx * cx + cy * cy) * by) / (2 * cross)
    uy = (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / (2 * cross)
    start = math.atan2(-uy, -ux)
    mid = (math.atan2(by - uy, bx - ux) - start) % math.tau
    end = (math.atan2(cy - uy, cx - ux) - start) % math.tau
    return (a[0] + ux, a[1] + uy), math.hypot(ux, uy), end if mid < end else end - math.tau


def track_length(track) -> float:
    """True length in mm: chord for segments, radius x sweep for arcs."""
    if track["kind"] == "segment":
        return math.dist(track["start"], track["end"])
    _, radius, sweep = _arc(track)
    return radius * abs(sweep)


def _key(value):
    return json.dumps(value, sort_keys=True)


class _Compare(_Polygons):
    """Tolerance-aware item comparison."""

    def anchor(self, kind, item, resolved):
        if kind in ("tracks", "vias"):
            return 0.0  # their buckets already hold every exact geometry field
        polygons = (item["outline"] if kind == "zones" else item["polygons"] if kind == "copper_graphics"
                    else [p for layer in sorted(resolved) for p in resolved[layer]])
        bbox = self._entry(polygons)[2]
        return 0.0 if bbox is None else bbox[0]

    def _poly(self, a, b, aspect, out):
        same = self.polygons(a, b)
        if same is None:
            out[0].add(aspect)
            return False
        if same == "tolerance":
            out[1].add("polygon_within_tolerance")
        return True

    def aspects(self, kind, a, b, ra, rb):
        """(differing aspects, equivalence notes, layers whose fill/flash differ)."""
        out = (set(), set(), set())
        aspects, notes, fill_layers = out
        for field, aspect in _EXACT[kind]:
            if a[field] != b[field]:
                aspects.add(aspect)
        if kind == "tracks":
            if a["start"] == b["start"] and a["end"] == b["end"]:
                reversed_ = False
            elif a["start"] == b["end"] and a["end"] == b["start"]:
                reversed_ = True
            else:
                aspects.add("position")
                return out
            if a["kind"] == b["kind"]:
                arc = a["kind"] == "arc"
                if arc and a["mid"] != b["mid"]:
                    aspects.add("shape")
                elif reversed_:
                    notes.add("reversed_arc" if arc else "endpoint_reversal")
        elif kind in ("pads", "vias"):
            for layer in sorted(set(ra) & set(rb)):
                if bool(ra[layer]) != bool(rb[layer]):
                    aspects.add("flash")
                    fill_layers.add(layer)
                elif ra[layer]:
                    self._poly(ra[layer], rb[layer], "shape", out)
        elif kind == "zones":
            self._poly(a["outline"], b["outline"], "shape", out)
            for layer in sorted(set(ra) | set(rb)):
                if not self._poly(ra.get(layer, []), rb.get(layer, []), "fill", out):
                    fill_layers.add(layer)
        elif kind == "copper_graphics":
            self._poly(a["polygons"], b["polygons"], "shape", out)
        elif kind == "footprints":
            for layer in sorted(set(a["courtyards"]) | set(b["courtyards"])):
                self._poly(a["courtyards"].get(layer, []), b["courtyards"].get(layer, []), "courtyard", out)
        return out

    def local(self, kind, a, b, owners, stack):
        """A changed item compared after its own move (local_change), as `local` in the docstring above;
        a and b are (item, selected copper or fill) records, owners the footprint UUID maps of both sides."""
        def own(item, selected):
            if kind in ("pads", "vias"):
                item = dict(item, copper=selected)
            return {k: v for k, v in item.items() if k not in ("copper_by_fill", "fills")}
        x, y = own(*a), own(*b)
        ids = [(i["id"] if kind == "footprints" else i.get("footprint") or "").lower() for i in (x, y)]
        pair = ((owners[0][ids[0]][0], owners[1][ids[1]][0])
                if ids[0] == ids[1] and all(i in side for i, side in zip(ids, owners)) else None)
        try:
            found = local_change(kind, x, y, pair, stack, self.tol)
        except (ContractError, GEOSException):  # the moved polygons could not be compared
            found = None
        if found is None:
            return {"classification": "unknown", "frame": None, "motion": None, "fields": None, "aspects": None}
        frame, motion, fields = found
        names = {**dict(_EXACT[kind]), **_SHAPE_FIELDS}
        return {"classification": "changed_after_alignment" if fields else "rigid_move", "frame": frame,
                "motion": motion and motion.record(), "fields": fields,
                "aspects": sorted({names.get(f, f) for f in fields})}

    def equivalent(self, kind, a, b):
        aspects, _, _ = self.aspects(kind, a[0], b[0], a[1], b[1])
        return not aspects & GEOMETRY_ASPECTS[kind]

    def candidates(self, kind, left, right=None):
        """Sorted key pairs with equal exact bucket fields and polygon anchors within tolerance."""
        groups = defaultdict(lambda: ([], []))
        for side, records in ((0, left), (1, left if right is None else right)):
            for key, (item, resolved) in records.items():
                groups[_bucket(kind, item)][side].append((self.anchor(kind, item, resolved), key))
        pairs = []
        for lefts, rights in groups.values():
            rights.sort()
            anchors = [a for a, _ in rights]
            for anchor, lk in lefts:
                for _, rk in rights[bisect_left(anchors, anchor - self.tol):bisect_right(anchors, anchor + self.tol)]:
                    if self.clock is not None:
                        self.clock.check()
                    if (right is not None or lk < rk) and self.equivalent(
                            kind, left[lk], (left if right is None else right)[rk]):
                        pairs.append((lk, rk))
        return sorted(pairs)

    def duplicates(self, kind, records):
        """key -> sorted keys of its group of equal copper (only groups of two or more)."""
        parent = {}

        def root(k):
            while parent.get(k, k) != k:
                k = parent[k]
            return k
        for a, b in self.candidates(kind, records):
            ra, rb = root(a), root(b)
            if ra != rb:
                parent[max(ra, rb)] = min(ra, rb)
        groups = defaultdict(list)
        for key in sorted(parent.keys() | set(parent.values())):
            groups[root(key)].append(key)
        return {key: group for group in groups.values() for key in group}


def _bucket(kind, item):
    if kind == "pads":
        return item["net"], item["kind"], item["plated"], tuple(item["layers"]), _key(item["drill"])
    if kind == "vias":
        return (item["net"], item["kind"], tuple(item["layers"]), item["diameter"], item["drill"],
                tuple(item["pos"]))
    if kind == "tracks":
        return (item["net"], item["layer"], item["width"], item["kind"],
                tuple(sorted((tuple(item["start"]), tuple(item["end"])))))
    if kind == "zones":
        return item["net"], tuple(item["layers"]), item["rule_area"], _key(item["rules"])
    return item["net"], item["layer"]


def _unwrap(value, role):
    if isinstance(value, dict) and value.get("schema") == RESULT_SCHEMA:
        try:
            validate_result(value)
        except ContractError as exc:
            raise ContractError(f"/{role}{exc.path}", exc.reason) from None
        if value["schema_version"] != GEOMETRY_SCHEMA:
            raise ContractError(f"/{role}/schema_version", "expected a kai.pcb-geometry/1 result")
        if not value["ok"]:
            error = _Incomplete if value["completeness"] == "incomplete" else ContractError
            raise error(f"/{role}", "a complete, successful geometry envelope is required")
        return value["data"]
    return value


def _load(value, role):
    if type(value) is Snapshot:
        expected = _unwrap(value.result, role)
        if value.geometry_path is None:
            raise ContractError(f"/{role}/geometry_path", "complete Snapshot requires a geometry path")
        geometry, digest = _load(value.geometry_path, role)
        if geometry != expected:
            raise ContractError(f"/{role}/geometry_path", "geometry file differs from Snapshot envelope")
        return geometry, digest
    if isinstance(value, (str, Path)):
        raw = Path(value).read_bytes()
        return _unwrap(json.loads(raw.decode("utf-8")), role), hashlib.sha256(raw).hexdigest()
    if isinstance(value, dict):
        raw = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
        return _unwrap(value, role), hashlib.sha256(raw).hexdigest()
    raise ContractError(f"/{role}", "expected canonical geometry, a P2 envelope, a JSON path or Snapshot")


def _validate(geometry, role):
    try:
        validate_geometry(geometry)
    except ContractError as exc:
        error = _Incomplete if exc.reason.startswith("unsupported required geometry") else ContractError
        raise error(f"/{role}{exc.path}", exc.reason) from None


def _resolve(geometry, state, role):
    """kind -> {lower-case UUID: (item, selected pad/via copper or zone fill)}; never another state."""
    single = {"saved": "saved", "refilled": "refill"}[state]
    sides = {}
    for kind in KINDS:
        records = {}
        for i, item in enumerate(geometry.get(kind, [])):
            selected = None
            if kind in ("pads", "vias"):
                states, path = item.get("copper_by_fill"), f"/{role}/{kind}/{i}/copper_by_fill/{state}"
                if states is None:
                    if geometry["provenance"]["fill_mode"] != single:
                        raise ContractError(path, "copper without per-fill states requires a single-state "
                                                  "extraction in the requested state")
                    selected = item["copper"]
                elif states[state] is None:
                    raise ContractError(path, "requested copper fill state was not extracted")
                else:
                    selected = states[state]
            elif kind == "zones":
                selected = item["fills"][state]
                if selected is None:
                    raise ContractError(f"/{role}/zones/{i}/fills/{state}", "requested zone fill state was not extracted")
            records[item["id"].lower()] = (item, selected)
        sides[kind] = records
    return sides


def _out(kind, record):
    item, selected = record
    if kind in ("pads", "vias"):
        return dict(item, copper=selected)
    return dict(item, fill=selected) if kind == "zones" else item


def _nets(kind, *items):
    return [] if kind == "footprints" else sorted({i["net"] for i in items})


def _net_list(value, name):
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or any(not isinstance(n, str) for n in value)
            or len(set(value)) != len(value)):
        raise ContractError("/parameters/" + name, "expected null or a list of unique net names")
    return sorted(value)


def _compute(base, new, base_fills, new_fills, nets, detail, warnings, clock=None):
    pb, pn = base["provenance"], new["provenance"]
    for key in ("tolerance", "kicad_version"):
        if pb[key] != pn[key]:
            raise ContractError("/new/provenance/" + key, f"inputs differ in {key} ({pb[key]!r} vs {pn[key]!r}); "
                                                         "not comparable on equal terms")
    if base["frame"] != new["frame"]:
        raise ContractError("/new/frame", "inputs use different board frames; not comparable on equal terms")
    for role, provenance in (("base", pb), ("new", pn)):
        if provenance["simulated_removals"]:
            warnings.append(f"{role} geometry is counterfactual ({len(provenance['simulated_removals'])} "
                            "simulated removals)")
    known = set(base["nets"]) | set(new["nets"])
    for name, value in (("nets", nets), ("detail", detail)):
        for net in value or ():
            if net not in known:
                raise ContractError("/parameters/" + name, f"unknown net {net!r}")
    tol = pb["tolerance"]
    compare = _Compare(tol, clock)
    sides = _resolve(base, base_fills, "base"), _resolve(new, new_fills, "new")
    owners = [side["footprints"] for side in sides]

    def keep(kind, *items):
        return nets is None or kind == "footprints" or any(i["net"] in nets for i in items)

    identity = {c: [] for c in _CLASSES}
    geometry = {"reidentified": [], "added": [], "removed": []}
    duplicates = {"base": [], "new": []}
    counts = {}
    for kind in KINDS:
        if clock is not None:
            clock.check()
        all_b, all_n = sides[0][kind], sides[1][kind]
        shared = sorted(k for k in all_b.keys() & all_n.keys() if keep(kind, all_b[k][0], all_n[k][0]))
        kept = set(shared)
        b = {k: all_b[k] for k in sorted(all_b) if k in kept or (k not in all_n and keep(kind, all_b[k][0]))}
        n = {k: all_n[k] for k in sorted(all_n) if k in kept or (k not in all_b and keep(kind, all_n[k][0]))}
        c = dict.fromkeys(_CLASSES + ("unchanged", "reidentified"), 0)
        moved = set()  # shared copper whose own copper is not equivalent across the sides
        for key in shared:
            if clock is not None:
                clock.check()
            rb, rn = b[key], n[key]
            aspects, notes, fill_layers = compare.aspects(kind, rb[0], rn[0], rb[1], rn[1])
            entry = {"kind": kind, "id": rn[0]["id"], "nets": _nets(kind, rb[0], rn[0])}
            if kind in COPPER_KINDS and aspects & GEOMETRY_ASPECTS[kind]:
                moved.add(key)
            if not aspects:
                if not notes:
                    c["unchanged"] += 1
                    continue
                cls = "equivalent"
                entry["notes"] = sorted(notes)
            elif aspects <= FILL_ASPECTS:
                cls = "fill_only"
                entry.update(aspects=sorted(aspects), layers=sorted(fill_layers), before=_out(kind, rb),
                             after=_out(kind, rn))
            else:
                cls = "modified"
                entry.update(aspects=sorted(aspects), notes=sorted(notes), before=_out(kind, rb), after=_out(kind, rn),
                             local=compare.local(kind, rb, rn, owners, base["layers"]))
                if "net" in aspects:
                    entry["net_change"] = {"before": rb[0]["net"], "after": rn[0]["net"]}
                if kind == "tracks":
                    entry["length_mm"] = {"before": track_length(rb[0]), "after": track_length(rn[0])}
            identity[cls].append(entry)
            c[cls] += 1
        removed = {k: v for k, v in b.items() if k not in all_n}
        added = {k: v for k, v in n.items() if k not in all_b}
        pairs, groups = {}, ({}, {})
        if kind in COPPER_KINDS:
            groups = compare.duplicates(kind, b), compare.duplicates(kind, n)
            for side, side_groups, records in (("base", groups[0], b), ("new", groups[1], n)):
                for group in sorted({tuple(g) for g in side_groups.values()}):
                    duplicates[side].append({"kind": kind, "ids": [records[k][0]["id"] for k in group]})
            # One-to-one by multiplicity: removed<->added first, then against copper changed in place.
            used = set()
            for pool_b, pool_n in ((removed, added), (None, None)):
                if pool_b is None:
                    pool_b = {k: b[k] for k in sorted((removed.keys() - pairs.keys()) | moved)}
                    pool_n = {k: n[k] for k in sorted((added.keys() - used) | moved)}
                for rk, ak in compare.candidates(kind, pool_b, pool_n):
                    if rk not in pairs and ak not in used and not (rk in moved and ak in moved):
                        pairs[rk] = ak
                        used.add(ak)
        paired_new = {ak: rk for rk, ak in pairs.items()}
        for cls, records, side, side_groups, partner, label in (
                ("removed", removed, b, groups[0], pairs, "before"),
                ("added", added, n, groups[1], paired_new, "after")):
            for key, record in records.items():
                entry = {"kind": kind, "id": record[0]["id"], "nets": _nets(kind, record[0]),
                         "geometry": None, "duplicate_of": [], label: _out(kind, record)}
                if kind == "tracks":
                    entry["length_mm"] = track_length(record[0])
                if kind in COPPER_KINDS:
                    group = [k for k in side_groups.get(key, []) if k != key]
                    entry["duplicate_of"] = [side[k][0]["id"] for k in group]
                    if key in partner:
                        entry["geometry"] = "reidentified"
                        entry["equivalent_to"] = (n if cls == "removed" else b)[partner[key]][0]["id"]
                    else:
                        entry["geometry"] = cls
                        geometry[cls].append({"kind": kind, "id": entry["id"], "nets": entry["nets"],
                                              "duplicate_of": entry["duplicate_of"]})
                identity[cls].append(entry)
                c[cls] += 1
        for rk, ak in sorted(pairs.items()):
            aspects, notes, _ = compare.aspects(kind, b[rk][0], n[ak][0], b[rk][1], n[ak][1])
            geometry["reidentified"].append({
                "kind": kind, "base_id": b[rk][0]["id"], "new_id": n[ak][0]["id"],
                "nets": _nets(kind, b[rk][0], n[ak][0]), "partner_modified": rk in moved or ak in moved,
                "other_aspects": sorted(aspects), "notes": sorted(notes)})
            c["reidentified"] += 1
        counts[kind] = c

    by_net = defaultdict(lambda: {"added": 0, "removed": 0, "modified": 0, "fill_only": 0, "reidentified": 0,
                                  "added_track_mm": 0.0, "removed_track_mm": 0.0})
    for cls in ("added", "removed"):
        for e in identity[cls]:
            if e["kind"] in COPPER_KINDS and e["geometry"] != "reidentified":
                by_net[e["nets"][0]][cls] += 1
                if e["kind"] == "tracks":
                    by_net[e["nets"][0]][cls + "_track_mm"] += e["length_mm"]
    for cls in ("modified", "fill_only"):
        for e in identity[cls]:
            if e["kind"] in COPPER_KINDS:
                for net in e["nets"]:
                    by_net[net][cls] += 1
    for e in geometry["reidentified"]:
        for net in e["nets"]:
            by_net[net]["reidentified"] += 1

    outline = compare.polygons(base["outline"], new["outline"])
    board = {"layers": {"added": [l for l in new["layers"] if l not in base["layers"]],
                        "removed": [l for l in base["layers"] if l not in new["layers"]]},
             "nets": {"added": sorted(set(new["nets"]) - set(base["nets"])),
                      "removed": sorted(set(base["nets"]) - set(new["nets"]))},
             "outline": {"exact": "equal", "tolerance": "within_tolerance", None: "changed"}[outline]}
    board_changed = (board["outline"] == "changed"
                     or any(board[k][d] for k in ("layers", "nets") for d in ("added", "removed")))
    changed = board_changed or identity["modified"] or any(
        e["geometry"] != "reidentified" for cls in ("added", "removed") for e in identity[cls])
    classification = ("changed" if changed else "fill_only" if identity["fill_only"]
                      else "equivalent" if identity["equivalent"] or geometry["reidentified"] else "identical")

    omitted = {}
    if detail is not None:
        wanted = set(detail)
        for view, lists in (("identity", identity), ("geometry", geometry)):
            for cls, entries in list(lists.items()):
                kept = [e for e in entries if e["kind"] == "footprints" or wanted & set(e["nets"])]
                omitted[f"{view}.{cls}"] = len(entries) - len(kept)
                lists[cls] = kept
    return {
        "model": VERSION, "units": "mm", "tolerance": tol,
        "fills": {"base": base_fills, "new": new_fills},
        "filters": {"nets": nets, "detail": detail, "net_filter_exempt": ["footprints"],
                    "detail_omitted": omitted},
        "classification": classification, "board": board, "counts": counts,
        "by_net": dict(sorted(by_net.items())), "identity": identity, "geometry": geometry,
        "duplicates": duplicates,
    }


def diff(base, new, *, base_fills, new_fills, nets=None, detail=None, budgets=None) -> dict:
    """Compare two canonical geometries; return a P1 result envelope (diagnostic only)."""
    from .pcb_query import Budgets, check_budgets, check_input_size, execute
    budgets = Budgets() if budgets is None else budgets
    budget_parameters = check_budgets(budgets)
    for name, value in (("base_fills", base_fills), ("new_fills", new_fills)):
        if value not in FILL_STATES:
            raise ContractError("/parameters/" + name, "expected 'saved' or 'refilled'")
    nets, detail = _net_list(nets, "nets"), _net_list(detail, "detail")
    parameters = {"base_fills": base_fills, "new_fills": new_fills, "nets": nets, "detail": detail,
                  "budgets": budget_parameters}
    def compute(clock, hashes, warnings):
        hashes.update(base=None, new=None)
        geometries = []
        for role, value in (("base", base), ("new", new)):
            clock.check()
            check_input_size(value, role, budgets)
            geometry, hashes[role] = _load(value, role)
            _validate(geometry, role)
            for key, digest in geometry["provenance"]["input_hashes"].items():
                hashes[f"{role}/{key}"] = digest
            geometries.append(geometry)
        clock.check()
        return _compute(*geometries, base_fills, new_fills, nets, detail, warnings, clock=clock)
    return execute(VERSION, __file__, parameters, budgets, compute)


def changed_copper(result: dict) -> dict:
    """The kai.pcb-changed-copper/1 selection (module docstring) of a full-detail diff result."""
    validate_result(result)
    if not result["ok"] or result["schema_version"] != VERSION:
        raise ContractError("/result", "a complete, successful kai.pcb-diff/1 result is required")
    data = result["data"]
    if data["filters"]["detail"] is not None:
        raise ContractError("/parameters/detail", "changed-copper selection requires full detail (detail=None)")
    identity = data["identity"]

    def copper(cls):
        return [e for e in identity[cls] if e["kind"] in COPPER_KINDS]
    modified, metadata = [], []
    for e in copper("modified"):
        if set(e["aspects"]) & (GEOMETRY_ASPECTS[e["kind"]] | FILL_ASPECTS):
            modified.append({k: e[k] for k in ("kind", "id", "aspects", "before", "after")})
        else:
            metadata.append({k: e[k] for k in ("kind", "id", "aspects")})
    return {
        "schema": SELECTION_SCHEMA, "tolerance": data["tolerance"], "fills": data["fills"],
        "nets": data["filters"]["nets"],
        "added": [{k: e[k] for k in ("kind", "id", "duplicate_of", "after")}
                  for e in copper("added") if e["geometry"] != "reidentified"],
        "removed": [{k: e[k] for k in ("kind", "id", "duplicate_of", "before")}
                    for e in copper("removed") if e["geometry"] != "reidentified"],
        "modified": modified,
        "fill_only": [{k: e[k] for k in ("kind", "id", "aspects", "layers", "before", "after")}
                      for e in copper("fill_only")],
        "metadata_only": metadata,
    }
