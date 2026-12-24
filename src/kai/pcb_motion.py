"""Rigid motion of canonical PCB items: does an item's move explain its change, or did the item itself change?

Shared by pcb_build (exact edit verification), acceptance (the motion convention) and the pcb_diff and pcb_scope
diagnostics. It imports neither of them, nor shapely before a polygon comparison needs it.
"""
from __future__ import annotations

import math

from .pcb_contract import ContractError


# KiCad stores whole nanometres, so a stored value lies within 1 nm of the request.
NM = 1e-6 + 1e-12
# Board files keep angles to 8 decimals; canonical footprint rotations keep 4 (kicad_ops facts).
FOOTPRINT_ROTATION = 5e-5 + 1e-8
EXACT = 1e-9  # float noise on stored values: for items that did not turn, whose coordinates must agree to the nanometre
# Descriptive fields a newer extraction may add; one side lacking them is no change of the item.
DIAGNOSTIC_FIELDS = frozenset({"name"})


def _motion(before_rot: float, after_rot: float, flipped: bool) -> tuple:
    """(angle, flipped) of the rigid motion (_place) that takes an item at KiCad orientation before_rot to
    after_rot: a turn by their difference; for a flip, which mirrors y and negates the orientation, their sum."""
    return ((before_rot + after_rot) if flipped else (after_rot - before_rot)) % 360.0, flipped


def _place(v, angle: float, flipped: bool) -> tuple:
    """Vector v mirrored in y when `flipped` (as KiCad flips footprints), then turned by `angle` (KiCad's sense)."""
    x, y = v[0], (-v[1] if flipped else v[1])
    a = math.radians(angle)
    return x * math.cos(a) + y * math.sin(a), -x * math.sin(a) + y * math.cos(a)


def _ring(ring):
    points = [(float(x), float(y)) for x, y in ring]
    if points[0] == points[-1]:
        points.pop()
    if sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(points, points[1:] + points[:1])) < 0:
        points.reverse()
    i = min(range(len(points)), key=points.__getitem__)
    return tuple(points[i:] + points[:i])


class _Polygons:
    """Tolerance-aware polygon set comparison with per-polygon-list caches."""

    def __init__(self, tolerance, clock=None):
        self.tol = tolerance
        self.clock = clock
        self._cache = {}  # id(list) -> (list kept alive, canonical, bbox, shape)

    def _entry(self, polygons):
        if self.clock is not None:
            self.clock.check()
        entry = self._cache.get(id(polygons))
        if entry is None:
            canonical = tuple(sorted((_ring(p["outer"]), tuple(sorted(_ring(h) for h in p["holes"])))
                                     for p in polygons))
            points = [pt for outer, _ in canonical for pt in outer]
            bbox = ((min(x for x, _ in points), min(y for _, y in points),
                     max(x for x, _ in points), max(y for _, y in points)) if points else None)
            entry = self._cache[id(polygons)] = [polygons, canonical, bbox, None]
        return entry

    def _shape(self, entry):
        if entry[3] is None:
            from shapely.geometry import Polygon  # imported here: acceptance, so the CLI, imports this module
            from shapely.ops import unary_union
            parts = [Polygon(p["outer"], p["holes"]) for p in entry[0]]
            if any(not p.is_valid for p in parts):
                raise ContractError("/geometry", "invalid polygon topology; no silent geometry repair")
            entry[3] = unary_union(parts)
        return entry[3]

    def polygons(self, a, b):
        """'exact', 'tolerance' or None (different)."""
        ea, eb = self._entry(a), self._entry(b)
        if ea[1] == eb[1]:
            return "exact"
        if ea[2] is None or eb[2] is None or any(abs(p - q) > self.tol for p, q in zip(ea[2], eb[2])):
            return None
        sa, sb = self._shape(ea), self._shape(eb)
        if sa.difference(sb.buffer(self.tol)).is_empty and sb.difference(sa.buffer(self.tol)).is_empty:
            return "tolerance"
        return None


def _angle(a, b, tolerance) -> bool:
    return abs((a - b + 180.0) % 360.0 - 180.0) <= tolerance


def _flip_layer(name: str, stack: list) -> str:
    """KiCad's FlipLayer: copper mirrors in the board's stack (F.Cu <-> B.Cu, In1.Cu <-> the last inner layer),
    a front technical layer swaps with its back one (F.Mask <-> B.Mask), any other layer stays."""
    if name in stack:
        return stack[-1 - stack.index(name)]
    side, dot, rest = name.partition(".")
    return ("B" if side == "F" else "F") + dot + rest if dot and side in ("F", "B") else name


class _Motion:
    """The rigid motion KiCad gives a placed footprint and the items it owns (_motion, _place): mirrored
    in y about the footprint when it changes side, turned, carried to its new position.

    A point may land KiCad's nanometre, plus the source's 4-decimal footprint rotation times its distance from
    the footprint, off the computed place; shapes are compared within the source tolerance on top. When its
    footprint flips, KiCad mirrors a footprint text by half a turn and may turn it upright again (keep-upright,
    with a justification the source does not carry): its orientation counts modulo 180 degrees then. nm and turn
    are the stored rounding of a coordinate (mm) and of the footprint rotation (degrees).
    """

    def __init__(self, before: dict, after: dict, rotation: float, stack: list, *, nm=NM, turn=FOOTPRINT_ROTATION):
        self.nm, self.rounding = nm, turn
        self.origin, self.target, self.stack = before["pos"], after["pos"], stack
        self.flipped = before["side"] != after["side"]
        self.angle = _motion(before["rotation"], rotation, self.flipped)[0]

    def record(self) -> dict:
        """The motion as reported by the diagnostics: footprint anchor or item offset, turn and mirroring."""
        return {"dx_mm": round(self.target[0] - self.origin[0], 6), "dy_mm": round(self.target[1] - self.origin[1], 6),
                "rotation_deg": round(self.angle, 4) % 360.0, "flipped": self.flipped}

    def point(self, p) -> list:
        dx, dy = _place((p[0] - self.origin[0], p[1] - self.origin[1]), self.angle, self.flipped)
        return [self.target[0] + dx, self.target[1] + dy]

    def margin(self, points) -> float:
        reach = max((math.dist(p, self.origin) for p in points), default=0.0)
        return 2 * self.nm + reach * math.radians(self.rounding)

    def near(self, a, b) -> bool:
        return math.dist(self.point(a), b) <= self.margin([a])

    def turn(self, a, b, *, half=False) -> bool:
        """Orientation b is a's turned by the motion (negated first when it mirrors); half: modulo 180 degrees."""
        expected = self.angle - a if self.flipped else self.angle + a
        return any(_angle(b, expected + k, self.rounding) for k in ((0.0, 180.0) if half else (0.0,)))

    def layer(self, name: str) -> str:
        return _flip_layer(name, self.stack) if self.flipped else name

    def layers(self, a, b) -> bool:
        return sorted(self.layer(name) for name in a) == sorted(b)

    def shapes(self, a, b, tolerance) -> bool:
        rings = [[poly["outer"], *poly["holes"]] for poly in a]
        moved = [{"outer": [self.point(p) for p in r[0]], "holes": [[self.point(p) for p in h] for h in r[1:]]}
                 for r in rings]
        reach = [p for r in rings for ring in r for p in ring]
        return _Polygons(tolerance + self.margin(reach)).polygons(moved, b) is not None

    def layer_map(self, a, b, tolerance, *, flash=False) -> bool:
        """Per-layer shapes under the motion; flash: a layer may also switch between flashed and not."""
        if a is None or b is None:
            return a is b
        moved = {self.layer(name): polygons for name, polygons in a.items()}
        return set(moved) == set(b) and all(
            (flash and bool(moved[name]) != bool(b[name])) or self.shapes(moved[name], b[name], tolerance)
            for name in b)


def _unexplained(kind: str, x: dict, y: dict, m: _Motion, skip: set, tolerance: float):
    """The fields of a moved item that its motion does not explain: positions, orientations, layers and shapes
    not where the motion puts them, and any other field (sizes, drills, nets, flags) that changed, except those in
    `skip`. A field only one side has comes first, unless it is a diagnostic one (DIAGNOSTIC_FIELDS)."""
    def drill(a, b):
        return (a is None) == (b is None) and (a is None or (
            (a["shape"], a["size"]) == (b["shape"], b["size"]) and m.near(a["pos"], b["pos"])
            and m.turn(a["rotation"], b["rotation"])))

    def fills(flash):
        return lambda a, b: set(a) == set(b) and all(m.layer_map(a[s], b[s], tolerance, flash=flash) for s in a)

    def text(a, b):
        return (set(a) == set(b) and m.near(a["pos"], b["pos"]) and m.layer(a["layer"]) == b["layer"]
                and m.turn(a["rotation"], b["rotation"], half=m.flipped))

    def shapes(a, b):
        return m.shapes(a, b, tolerance)

    pad = {"pos": m.near, "rotation": m.turn, "drill": drill}
    rules = {"footprints": {"courtyards": lambda a, b: m.layer_map(a, b, tolerance), "reference_text": text},
             "pads": {**pad, "layers": m.layers, "copper": lambda a, b: m.layer_map(a, b, tolerance, flash=True),
                      "copper_by_fill": fills(True)},
             "non_copper_pads": {**pad, "technical_layers": m.layers},
             "zones": {"layers": m.layers, "outline": shapes, "fills": fills(False)},
             "copper_graphics": {"layer": lambda a, b: m.layer(a) == b, "polygons": shapes},
             "vias": {"pos": m.near, "copper": lambda a, b: m.layer_map(a, b, tolerance, flash=True)},
             "tracks": {"start": m.near, "mid": m.near, "end": m.near}}[kind]
    yield from sorted((set(x) ^ set(y)) - DIAGNOSTIC_FIELDS)
    for field in sorted((set(x) & set(y)) - skip):
        rule = rules.get(field)
        if not (x[field] == y[field] if rule is None else rule(x[field], y[field])):
            yield field


def _shift(a, b, stack: list) -> _Motion:
    """The exact translation that takes point a to point b."""
    return _Motion({"pos": a, "rotation": 0.0, "side": None}, {"pos": b, "side": None}, 0.0, stack,
                   nm=EXACT, turn=EXACT)


def _outline_shift(a: list, b: list, stack: list, tolerance: float):
    """The translation between two polygon lists: one common nanometre offset of corresponding vertices, or none
    when they are equal in place. None when neither holds: no alignment is ever fitted to the polygons."""
    rings = [[r for poly in polygons for r in (poly["outer"], *poly["holes"])] for polygons in (a, b)]
    if ([len(p["holes"]) for p in a], [len(r) for r in rings[0]]) == ([len(p["holes"]) for p in b],
                                                                      [len(r) for r in rings[1]]):
        pairs = [pq for r, s in zip(*rings) for pq in zip(r, s)]
        if len({(round((q[0] - p[0]) * 1e6), round((q[1] - p[1]) * 1e6)) for p, q in pairs}) == 1:
            return _shift(*pairs[0], stack)
    return _shift([0.0, 0.0], [0.0, 0.0], stack) if _Polygons(tolerance).polygons(a, b) is not None else None


def _shared_copper(x: dict, y: dict, m: _Motion) -> tuple:
    """Pads or vias x and y with copper only on the layers both have after the motion, when there are any: a layer
    gained or lost is a change of `layers`, not of the copper shape."""
    shared = {m.layer(name) for name in x.get("copper", ())} & set(y.get("copper", ()))
    if not shared:
        return x, y
    return ({**x, "copper": {k: v for k, v in x["copper"].items() if m.layer(k) in shared}},
            {**y, "copper": {k: v for k, v in y["copper"].items() if k in shared}})


def local_change(kind: str, x: dict, y: dict, owners, stack: list, tolerance: float):
    """(frame, motion, unexplained fields) of an item present on both sides, each compared in its own frame.

    A footprint and the items it owns move with the footprint: owners is its (before, after) pair, or None when
    they have no common owner. A board item only translates: a via by its position, a track by its start (or, when
    reversed, its end), a zone or graphic by _outline_shift. None when no alignment is defined.
    """
    skip = {"id", "length"}
    if kind == "footprints" or x.get("footprint") or y.get("footprint"):
        if owners is None:
            return None
        before, after = owners
        placed = ("pos", "rotation", "side")
        # Both rotations are rounded here; a footprint that stayed in place leaves its items no rounding at all.
        rounding = ({"nm": EXACT, "turn": EXACT} if all(before[k] == after[k] for k in placed)
                    else {"turn": 2 * FOOTPRINT_ROTATION})
        motion = _Motion(before, after, after["rotation"], stack, **rounding)
        if kind == "footprints":
            skip.update(placed)
        return "footprint", motion, list(_unexplained(kind, *_shared_copper(x, y, motion), motion, skip, tolerance))
    if kind == "tracks":
        found = []
        for z in (y, {**y, "start": y["end"], "end": y["start"]}):
            motion = _shift(x["start"], z["start"], stack)
            found.append((motion, list(_unexplained(kind, x, z, motion, skip, tolerance))))
        motion, fields = min(found, key=lambda entry: len(entry[1]))
        # Without a common shape there is no move to report.
        return "item", None if {"mid", "end"} & set(fields) else motion, fields
    if kind == "vias":
        motion = _shift(x["pos"], y["pos"], stack)
    else:
        key = "outline" if kind == "zones" else "polygons"
        motion = _outline_shift(x[key], y[key], stack, tolerance)
        if motion is None:
            return None
    return "item", motion, list(_unexplained(kind, *_shared_copper(x, y, motion), motion, skip, tolerance))
