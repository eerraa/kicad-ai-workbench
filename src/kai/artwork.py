"""What changed in the artwork of parts between two boards: the paste and mask apertures of their pads, their drawings
on the silkscreen, courtyard, fabrication and other layers, and their own zones and rule areas (kicad_ops facts,
"artwork").

Only the review breakdown of strict DRC (acceptance.review_classes) reads this. No check and no gate decides by it.
"""
from __future__ import annotations

from collections import Counter, defaultdict

from .rules import _ZERO_UUID

# Coordinates in a part's own frame that differ by no more than this (nm) are equal: KiCad rounds them to the nm
# each time the part is turned (kicad_ops TURN_ROUNDING_NM).
TOL_NM = 10
# Kind of change by layer without its side; "pad" stands for the paste, mask and other apertures of a pad, "zone" for a
# zone or rule area on any layer.
_KINDS = {"pad": "paste/mask", "zone": "zone/rule area", "Mask": "paste/mask", "Paste": "paste/mask",
          "SilkS": "silkscreen", "CrtYd": "courtyard", "Fab": "fabrication"}


def _kind(drawing: str) -> str:
    return _KINDS.get(drawing.split(" ", 1)[0].split(".")[-1], "other graphics")


def _near(p, q) -> bool:
    return len(p) == len(q) and all(abs(a - b) <= TOL_NM for a, b in zip(p, q))


def _same_line(a: list, b: list, closed: bool) -> bool:
    """Whether two lists of points are the same line; a closed one may start anywhere and run either way."""
    if len(a) != len(b):
        return False
    return any(_near(a[0], c[i]) and all(map(_near, a, c[i:] + c[:i]))
               for c in ((b, b[::-1]) if closed else (b,)) for i in range(len(b) if closed else 1))


def _alike(old: str, new: str) -> bool:
    """Whether two drawings ("layer settings form points") are the same up to the rounding of a turned part."""
    if old == new:
        return True
    a, b = old.split(" ", 3), new.split(" ", 3)
    if a[:3] != b[:3]:
        return False
    lines = [[[tuple(map(int, p.split(","))) for p in line.split()] for line in x[3].split(" / ")] for x in (a, b)]
    return len(lines[0]) == len(lines[1]) and all(_same_line(p, q, a[2] == "ring") for p, q in zip(*lines))


def _kinds(old: list, new: list) -> list:
    """The kinds of the items ("KIID drawing") that the other list does not have, under whatever KIID."""
    a, b = Counter(old), Counter(new)
    a, b = a - b, b - a
    if not a and not b:
        return []
    by_id = defaultdict(list)
    for item in b.elements():
        uid, drawing = item.split(" ", 1)
        by_id[uid].append(drawing)
    left = Counter()
    for item in a.elements():
        uid, drawing = item.split(" ", 1)
        if (twin := next((d for d in by_id[uid] if _alike(drawing, d)), None)) is None:
            left[drawing] += 1
        else:
            by_id[uid].remove(twin)
    right = Counter(d for drawings in by_id.values() for d in drawings)
    return list(dict.fromkeys(_kind(d) for d in [*(left - right), *(right - left)]))


def artwork_changes(base: dict, cand: dict) -> dict | None:
    """KIID -> kinds of artwork that differ, for each part, pad and drawing of both boards where any do; `unknown`
    where parts share a KIID. None: the facts of a side hold no artwork, so nothing is known."""
    if not all(isinstance(f.get("artwork"), list) for f in (base, cand)):
        return None

    def by_id(facts):
        parts, items = defaultdict(list), defaultdict(list)
        for part in facts["artwork"]:
            parts[part["id"]].append(part["items"])
            for item in part["items"]:
                items[item.split(" ", 1)[0]].append(item)
        return parts, items
    (old_parts, old_items), (new_parts, new_items) = by_id(base), by_id(cand)
    changed = {}
    for uid, news in new_parts.items():
        olds = old_parts.get(uid, [])
        if len(olds) == len(news) == 1:
            changed[uid] = _kinds(olds[0], news[0])
        elif olds and sorted(map(sorted, olds)) != sorted(map(sorted, news)):
            changed[uid] = ["unknown"]
    changed.update({uid: _kinds(old_items[uid], news) for uid, news in new_items.items() if uid in old_items})
    return {uid: kinds for uid, kinds in changed.items() if kinds and uid and uid != _ZERO_UUID}
