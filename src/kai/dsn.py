"""Specctra DSN parsing and editing (outline stripping, net exclusion, snap angle)."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .core import EXCLUDE_CLASS_PREFIX, write_text


# --------------------------------------------------------------------------
# Specctra DSN editing (exclude nets from Freerouting via a net class + -inc)
# --------------------------------------------------------------------------

def _dsn_tokens(text: str):
    i, n, last = 0, len(text), None
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "()":
            tok, i = ch, i + 1
        elif last == "string_quote":
            # `(string_quote ")` declares the quote character itself: a bare atom.
            j = i
            while j < n and not text[j].isspace() and text[j] != ")":
                j += 1
            tok, i = text[i:j], j
        elif ch == '"':
            j = text.index('"', i + 1)
            tok, i = text[i:j + 1], j + 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in '()':
                j += 1
            tok, i = text[i:j], j
        last = tok
        yield tok


def _dsn_parse(text: str):
    stack, cur = [], []
    for tok in _dsn_tokens(text):
        if tok == "(":
            stack.append(cur)
            cur = []
        elif tok == ")":
            done, cur = cur, stack.pop()
            cur.append(done)
        else:
            cur.append(tok)
    return cur[0]


def _dsn_dump(node, depth=0) -> str:
    if not isinstance(node, list):
        return node
    pad = "\n" + "  " * (depth + 1)
    parts, inline = [], True
    for child in node:
        if isinstance(child, list):
            inline = False
            parts.append(pad + _dsn_dump(child, depth + 1))
        else:
            parts.append((" " if parts else "") + child)
    return "(" + "".join(parts) + ("" if inline else "\n" + "  " * depth) + ")"


def _unquote(tok: str) -> str:
    return tok[1:-1] if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"' else tok


def _image_pin(pin: list) -> tuple:
    """KiCad's image pin (pin <padstack> [(rotate <deg>)] <pin_id> <x> <y>) as (pin_id, x, y)."""
    atoms = [t for t in pin[2:] if not isinstance(t, list)]
    if len(atoms) != 3:
        raise ValueError(f"unsupported DSN image pin: {_dsn_dump(pin)}")
    return atoms[0], float(atoms[1]), float(atoms[2])


def dsn_strip_outlines(dsn_path: Path) -> int:
    """Remove (outline ...) graphics from library images.

    Freerouting 2.5.0's native CLI crashes (UnsupportedFeatureError while
    serialising ComponentOutline for the board hash) and then hangs. Image
    outlines are silkscreen/courtyard graphics only; pads, keepouts and wiring
    are untouched, and KiCad DRC remains the referee for the result.
    """
    tree = _dsn_parse(dsn_path.read_text(encoding="utf-8", errors="surrogateescape"))
    library = next((c for c in tree if isinstance(c, list) and c and c[0] == "library"), None)
    removed = 0
    for image in (c for c in (library or []) if isinstance(c, list) and c and c[0] == "image"):
        keep = [c for c in image if not (isinstance(c, list) and c and c[0] == "outline")]
        removed += len(image) - len(keep)
        image[:] = keep
    write_text(dsn_path, _dsn_dump(tree) + "\n", errors="surrogateescape")
    return removed


SNAP_ANGLES = {90: "ninety_degree", 45: "fortyfive_degree"}


def hole_clearance(pad: float | None, footprint: float | None, netclass: float,
                   minimum: float) -> float:
    """KiCad local overrides take precedence (pad before footprint), but not over the board floor."""
    override = pad if pad is not None else footprint
    return max(minimum, override if override else netclass)


def dsn_hole_clearances(dsn_path: Path, holes: dict) -> dict:
    """Add absolute NPTH envelopes and per-instance plated-pin clearance classes.

    Geometry is in mm, supplied by KiCad, not reconstructed from image names. The
    envelope already includes clearance, so its keepout uses the zero-clearance
    class. Plated pins retain their real copper: enlarging their padstacks would
    let a route terminate on fictitious copper instead of the actual pad.
    """
    tree = _dsn_parse(dsn_path.read_text(encoding="utf-8", errors="surrogateescape"))
    children = lambda node, kind: [c for c in node if isinstance(c, list) and c and c[0] == kind]
    if children(tree, "unit") != [["unit", "um"]]:
        raise ValueError("hole clearances require KiCad's micrometre DSN export")
    structure = children(tree, "structure")[0]
    # Keepouts name each layer exactly as KiCad declared it (its quoting, non-ASCII names).
    layer_ids = {_unquote(c[1]): c[1] for c in children(structure, "layer")}
    count = 0
    for hole in holes["keepouts"]:
        kind, *coords = hole["shape"]
        for layer in hole["layers"]:
            if layer not in layer_ids:
                raise ValueError(f"hole keepout layer not in the DSN: {layer}")
            shape = [kind, layer_ids[layer]] + [f"{float(v) * 1000:.9f}".rstrip("0").rstrip(".") or "0"
                                               for v in coords]
            # ClearanceMatrix.getDefaultInstance names its zero row "null",
            # despite its JavaDoc calling that row "none".
            structure.append(["keepout", f"kaihole{count}", shape, ["clearance_class", "null"]])
            count += 1
    images = {_unquote(i[1]): i for i in children(children(tree, "library")[0], "image")}
    placements = {}
    for comp in children(children(tree, "placement")[0], "component"):
        for place in children(comp, "place"):
            placements[_unquote(place[1])] = (place, images[_unquote(comp[1])])
    values, assigned = {}, {}
    for hole in holes["pins"]:
        place, image = placements[hole["ref"]]
        # KiCad prints image coordinates with six significant digits.
        x, y = (float(f"{v * 1000:.6g}") for v in hole["pos"])
        pins = [pin_id for pin_id, *pos in map(_image_pin, children(image, "pin")) if pos == [x, y]]
        if not pins:
            raise ValueError(f"exported hole pin not found: {hole['ref']} at {hole['pos']}")
        for pin in pins:
            key = (hole["ref"], pin)
            assigned[key] = (place, max(hole["clearance"], assigned.get(key, (None, 0))[1]))
    for (_, pin), (place, clearance) in assigned.items():
        name = values.setdefault(clearance, f"kaiholepin{len(values)}")
        place.append(["pin", pin, ["clearance_class", name]])
    rules = ["rule"]
    for clearance, name in values.items():
        # New netclasses inherit the default matrix row, then max it with their
        # own clearance (Freerouting Network.addClearanceRule).
        for other in ("wire", "via", "pin", "smd", "area"):
            rules.append(["clearance", f"{clearance * 1000:g}", ["type", f"{name}_{other}"]])
        for other_clearance, other_name in values.items():
            rules.append(["clearance", f"{max(clearance, other_clearance) * 1000:g}",
                          ["type", f"{name}_{other_name}"]])
    if values:
        structure.append(rules)
    write_text(dsn_path, _dsn_dump(tree) + "\n", errors="surrogateescape")
    return {"keepouts": count, "pins": len(assigned), "minimum_mm": holes["minimum"]}


def dsn_set_snap_angle(dsn_path: Path, angle: int) -> str:
    """State the trace angle in the DSN structure: (snap_angle ninety_degree | fortyfive_degree).

    KiCad's DSN export writes none, and without one Freerouting 2.5.0 routes at 45 degrees
    (io/specctra/parser/Structure read_snap_angle). Any snap_angle already there is replaced.
    """
    tree = _dsn_parse(dsn_path.read_text(encoding="utf-8", errors="surrogateescape"))
    structure = next(c for c in tree if isinstance(c, list) and c and c[0] == "structure")
    structure[1:] = [["snap_angle", SNAP_ANGLES[angle]]] + [
        c for c in structure[1:] if not (isinstance(c, list) and c and c[0] == "snap_angle")]
    write_text(dsn_path, _dsn_dump(tree) + "\n", errors="surrogateescape")
    return SNAP_ANGLES[angle]


def dsn_exclude_nets(dsn_path: Path, exclude: set | None = None, only: set | None = None,
                     keep_as_class: set | None = None) -> dict:
    """Keep Freerouting away from nets it must not route.

    Freerouting 2.5.0 ignores `ignore_net_classes` during SMD fan-out, so a class
    alone is not enough. Excluded nets are therefore deleted from the DSN network
    (their pins become net-less obstacles); nets in `keep_as_class` (zone/plane
    nets the router must still see as connected copper) are only moved into an
    ignored KAI_EXCLUDE_* class. kai also strips any new copper on excluded nets
    after the session import, so the exclusion holds even if the router strays.

    exclude: nets to leave unrouted.  only: route exclusively these nets.
    """
    tree = _dsn_parse(dsn_path.read_text(encoding="utf-8", errors="surrogateescape"))
    network = next(c for c in tree if isinstance(c, list) and c and c[0] == "network")
    all_nets = {_unquote(c[1]) for c in network if isinstance(c, list) and c[0] == "net"}
    exclude = set(exclude or ())
    if only is not None:
        exclude |= all_nets - set(only)
    keep_as_class = set(keep_as_class or ()) & exclude
    removed_nets = sorted((exclude & all_nets) - keep_as_class)
    network[:] = [c for c in network
                  if not (isinstance(c, list) and c and c[0] == "net" and _unquote(c[1]) in removed_nets)]
    for cls in [c for c in network if isinstance(c, list) and c and c[0] == "class"]:
        cls[:] = [cls[0], cls[1]] + [i for i in cls[2:]
                                     if isinstance(i, list) or _unquote(i) not in removed_nets]
    exclude = keep_as_class
    moved: dict = {}
    new_classes = []
    for cls in [c for c in network if isinstance(c, list) and c and c[0] == "class"]:
        name = _unquote(cls[1])
        keep, take = [cls[0], cls[1]], []
        for item in cls[2:]:
            if not isinstance(item, list) and _unquote(item) in exclude:
                take.append(item)
            else:
                keep.append(item)
        if take:
            cls[:] = keep
            ex_name = f"{EXCLUDE_CLASS_PREFIX}_{re.sub(r'[^A-Za-z0-9_]', '_', name)}"
            rules = [c for c in keep[2:] if isinstance(c, list)]
            new_classes.append([ "class", ex_name] + take + json.loads(json.dumps(rules)))
            moved[ex_name] = [_unquote(t) for t in take]
    network.extend(new_classes)
    write_text(dsn_path, _dsn_dump(tree) + "\n", errors="surrogateescape")
    ignored = sorted(set().union(*moved.values())) if moved else []
    return {"classes": moved, "removed_from_network": len(removed_nets),
            "removed_sample": removed_nets[:40], "ignored_class_nets": ignored,
            "dsn_nets": len(all_nets)}
