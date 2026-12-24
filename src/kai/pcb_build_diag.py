"""Explanation of a build that pcb_build.verify_changes refused (diagnostic only).

Public API:
  explain(rejection, error, *, clock, limit=50) -> dict     kai.pcb-build-diagnosis/1, without its pictures
  diagnose(run, error, *, timeout_s) -> (path, lines)       writes it with up to PICTURES pictures into
                                                            scratch/pcb/build-diagnosis-<id>/; lines for the user

verify_changes stays the only judge. This module lists every difference it can refuse (pcb_build.item_changes), not
only the first, and each requested pad or track net the board does not hold; any other requested value it does not
hold (pcb_build.unmet_operations) is a note. It never repairs or retries anything.

An item: id, kind; changes [{field, reason, before, after}] (field null: the whole item; a long value is replaced by
its size, "requested" is an operation's own value); net before/after; position_mm (tracks: also start and end; an arc's
is its mid), bounds_mm of its copper, outline or courtyards (an item without any: its position), layers; footprint
and pad_number of what a footprint owns; contacts and implicated:
- contacts: the pads of the copper component the item belongs to, those an operation changed first, then the nearest
  (at most CONTACTS; contact_count has the total). KiCad propagates pad nets over connected copper but not through
  zone fills, so fills join nothing here. distance_mm is copper to copper on a shared layer, null without one.
  contacts is null for an item without copper of its own (footprints, zones, paste-only pads) or when the
  component was not analysed (analysis says why).
- implicated: the operations that may be behind the change, those through pads first, then the nearest.
  operation_index is the position in the delta's own operations array, as in /operations/<N> error paths
  (operation_basis "compiled_patch": in the operations derived from a kai.pcb-delta/2, which has none);
  execution_position is the order KiCad ran it in. certainty "owner": the operation places the item's own
  footprint; "connected_component": for a changed net, it changed or added copper of the component;
  "nearest_only": no such operation, but it changed a pad within NEAREST_MM outside the component. KiCad does not
  say why it changed a net: none of these is a proof.

analysis.status is "incomplete" with notes when time ran out, a step failed or something was refused that is not an
item change listed here (a board-level error, an operation's value the board does not hold); truncated says that
items beyond `limit` were only counted.
"""
from __future__ import annotations

import json
import time

import shapely
from shapely.strtree import STRtree

from . import core, pcb_io, pcb_render
from .pcb_build import KINDS, _items, item_changes, unmet_operations
from .pcb_connectivity import _analyse, _pieces
from .pcb_query import SIDE_LAYER, Budgets, Clock, polygons, resolve, stroke


SCHEMA = "kai.pcb-build-diagnosis/1"
CONTACTS = 10
NEAREST_MM = 1.0
PICTURES = 3
LINES = 5
COPPER = ("pads", "tracks", "vias", "copper_graphics")


def _brief(value):
    size = len(json.dumps(value))
    return value if size <= 200 else {"omitted_json_bytes": size}


def _place(kind, item, tolerance, budgets) -> dict:
    """Position, extent and layers of an item."""
    if kind == "tracks":
        bounds = [round(v, 6) for v in stroke(item, tolerance, budgets).bounds]
    else:
        shapes = (item["outline"] if kind == "zones" else item["polygons"] if kind == "copper_graphics" else
                  [poly for layer in item.get("copper", item.get("courtyards", {})).values() for poly in layer])
        xs, ys = zip(*([p for poly in shapes for p in poly["outer"]] or [item["pos"]]))
        bounds = [min(xs), min(ys), max(xs), max(ys)]
    out = {"position_mm": item.get("pos") or item.get("mid")
           or [(bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2]}
    if kind == "tracks":
        out.update(start=item["start"], end=item["end"])
    layers = ([SIDE_LAYER[item["side"]]] if kind == "footprints"
              else [item["layer"]] if "layer" in item else item.get("layers", []))
    return {**out, "bounds_mm": bounds, "layers": layers}


class _Copper:
    """Copper components of one geometry by net, as KiCad propagates nets: without zone fills."""

    def __init__(self, geometry, clock):
        self.geometry, self.clock, self.nets, self.pads = geometry, clock, {}, None
        self.sides = resolve(geometry, "saved", "geometry")

    def component(self, kind, uid, net):
        """(pieces of the item, pieces of everything else joined to it)."""
        if net not in self.nets:
            self.clock.check()
            tolerance = self.geometry["provenance"]["tolerance"]
            pieces = _pieces(self.sides, {net}, tolerance, self.clock.budgets, False)
            self.nets[net] = pieces, _analyse(pieces, tolerance, self.clock, {}, self.geometry["layers"])[0]
        pieces, components = self.nets[net]
        nodes = set().union(*(c["_nodes"] for c in components if any(n[:2] == (kind, uid) for n in c["_nodes"])))
        own = [p for p in pieces if p[0][:2] == (kind, uid)]
        return own, [p for p in pieces if p[0] in nodes and p[0][:2] != (kind, uid)]

    def near(self, own, distance):
        """{pad UUID: distance} of the pads whose copper is within `distance` of these pieces on their layer."""
        if self.pads is None:
            found = [(uid, layer, poly) for uid, (item, copper) in self.sides["pads"].items()
                     for layer in item["layers"] for poly in polygons(copper.get(layer, []))]
            self.pads = found, STRtree([poly for *_, poly in found])
        found, tree = self.pads
        out = {}
        for _, _, _, layer, shape, *_ in own:
            hits = tree.query(shape, predicate="dwithin", distance=distance).tolist()
            self.clock.charge_pairs(len(hits))
            for uid, other, poly in (found[i] for i in hits):
                if other == layer:
                    out[uid] = min(out.get(uid, distance), round(float(shapely.distance(shape, poly)), 6))
        return out


class _Operations:
    """Which operations changed or made an item, and in what way."""

    def __init__(self, rejection, old, new):
        self.ops, self.old, self.new = rejection.delta["operations"], old, new
        self.position = {index: n for n, index in enumerate(rejection.order)}
        self.placed, self.nets, self.made = {}, {}, {}
        for i, op in enumerate(self.ops):
            uid = (op.get("id") or "").lower()
            if op["op"] == "placement":
                self.placed[uid] = i
            elif op["op"] in ("pad_net", "track_net"):
                self.nets[uid] = i
            elif rejection.generated[i]:
                entry = rejection.generated_entries[i] or {}
                for made in (rejection.generated[i], *entry.get("geometry_ids", ())):
                    self.made[made.lower()] = i

    def owner(self, kind, uid, item):
        """The placement or instantiation of the footprint the item is or belongs to."""
        footprint = uid if kind == "footprints" else (item.get("footprint") or "").lower()
        return self.placed.get(footprint, self.made.get(footprint))

    def on(self, kind, uid):
        """[(operation index, basis)] of the operations that changed this piece of copper."""
        x, y = self.old[kind].get(uid), self.new[kind].get(uid)
        if x == y:
            return []
        out = []
        if uid in self.nets and x and y and x["net"] != y["net"]:
            out.append((self.nets[uid], "pad_net_changed" if kind == "pads" else "track_net_changed"))
        if (index := self.owner(kind, uid, y or x)) is not None:
            out.append((index, "moved_footprint" if x else "added_footprint"))
        elif uid in self.made:
            out.append((self.made[uid], "added_copper"))
        return out

    def entry(self, index, basis, certainty, kind, uid, distance):
        op = self.ops[index]
        return {"operation_index": index, "execution_position": self.position[index], "op": op["op"],
                "id": op.get("id"), "basis": basis, "certainty": certainty,
                "through": {"kind": kind, "id": uid}, "distance_mm": distance}


def _gap(own, pieces):
    """Smallest distance between two sets of pieces on a shared layer; None without one."""
    return min((round(float(shapely.distance(a[4], b[4])), 6) for a in own for b in pieces if a[3] == b[3]),
               default=None)


def _far(distance):
    return (distance is None, distance or 0.0)


def _contacts(kind, uid, item, copper, operations, pad_entry, net_changed):
    """(contacts, their number, implicated operations) of a copper item through its component."""
    own, joined = copper.component(kind, uid, item["net"])
    members = {}
    for piece in joined:
        members.setdefault(piece[0][:2], []).append(piece)
    reached = []
    for (other, other_uid), pieces in members.items():
        copper.clock.check()
        reached.append((other, other_uid, _gap(own, pieces)))
    # Pads give copper its net in KiCad: the pads an operation changed come first, then the nearest.
    reached.sort(key=lambda r: (r[0] != "pads", *_far(r[2]), r[0], r[1]))
    pads = [pad_entry(u, d, "connected_component") for k, u, d in sorted(
        (r for r in reached if r[0] == "pads"), key=lambda r: not operations.on("pads", r[1]))]
    count, contacts, implicated = len(pads), pads[:CONTACTS], []
    if net_changed:
        for other, other_uid, distance in reached:
            for index, basis in operations.on(other, other_uid):
                implicated.append(operations.entry(index, basis, "connected_component", other, other_uid, distance))
        if not implicated:
            near = copper.near(own, NEAREST_MM)
            for pad, distance in sorted(near.items(), key=lambda n: (n[1], n[0])):
                if (pad != uid and ("pads", pad) not in members and (made := operations.on("pads", pad))):
                    contacts.append(pad_entry(pad, distance, "nearest_only"))
                    implicated += [operations.entry(index, basis, "nearest_only", "pads", pad, distance)
                                   for index, basis in made]
    return contacts, count, implicated


def explain(rejection, error, *, clock, limit=50) -> dict:
    """Every unexplained change of a rejected edit, with where it is and what it touches (module docstring)."""
    before, after, delta = rejection.before, rejection.after, rejection.delta
    old, new = _items(before), _items(after)
    refs = {uid: fp["ref"] for side in (old, new) for uid, fp in side["footprints"].items()}
    found, paths = {}, set()
    for kind, uid, x, y, faults in item_changes(before, after, delta, rejection.generated,
                                                generated_entries=rejection.generated_entries):
        clock.check()
        changes = [{"field": field, "reason": reason, "before": _brief(x.get(field) if x and field else None),
                    "after": _brief(y.get(field) if y and field else None)} for field, reason in faults]
        if changes:
            found[kind, uid] = changes
            paths.update(f"/{kind}/{uid}" + (f"/{c['field']}" if c["field"] else "") for c in changes)
    for i, op in enumerate(delta["operations"]):
        if op["op"] not in ("pad_net", "track_net"):
            continue
        kind, uid = "pads" if op["op"] == "pad_net" else "tracks", op["id"].lower()
        if (item := new[kind].get(uid)) and item["net"] != op["net"]:
            found.setdefault((kind, uid), []).append(
                {"field": "net", "reason": f"not the net /operations/{i} sets", "requested": op["net"],
                 "before": old[kind][uid]["net"], "after": item["net"]})
            paths.add(f"/operations/{i}/net")
    unmet = {path: reason for path, reason in unmet_operations(before, after, delta, rejection.generated,
                                                               rejection.generated_entries) if path not in paths}
    if error.path not in paths:
        unmet.setdefault(error.path, error.reason)
    notes = [f"not an item change listed here: {path}: {reason}" for path, reason in unmet.items()]
    operations, sides, items = _Operations(rejection, old, new), {}, []

    def pad_entry(uid, distance, basis):
        x, y = old["pads"].get(uid), new["pads"].get(uid)
        pad = y or x
        return {"id": pad["id"], "ref": refs.get(pad["footprint"].lower()), "pad": pad["number"],
                "net_before": x and x["net"], "net_after": y and y["net"], "distance_mm": distance, "basis": basis}
    analysing = True
    for kind, uid in sorted(found, key=lambda k: (KINDS.index(k[0]), k[1]))[:limit]:
        x, y = old[kind].get(uid), new[kind].get(uid)
        item, changes = y or x, found[kind, uid]
        owner = uid if kind == "footprints" else (item.get("footprint") or "").lower()
        entry = {"id": item["id"], "kind": kind, "changes": changes,
                 "net": {"before": x and x.get("net"), "after": y and y.get("net")},
                 **_place(kind, item, before["provenance"]["tolerance"], clock.budgets),
                 "footprint": {"id": owner, "ref": refs.get(owner)} if owner else None,
                 "pad_number": item.get("number"), "contacts": None, "contact_count": None, "implicated": []}
        if (index := operations.owner(kind, uid, item)) is not None:
            entry["implicated"].append(operations.entry(
                index, "moved_footprint" if x else "added_footprint", "owner", kind, uid, 0.0))
        if kind in COPPER and analysing:
            try:
                side = "after" if y else "before"
                if side not in sides:
                    sides[side] = _Copper(after if y else before, clock)
                entry["contacts"], entry["contact_count"], reached = _contacts(
                    kind, uid, item, sides[side], operations, pad_entry, any(c["field"] == "net" for c in changes))
                seen = {e["operation_index"] for e in entry["implicated"]}
                for candidate in reached:
                    if candidate["operation_index"] not in seen:
                        seen.add(candidate["operation_index"])
                        entry["implicated"].append(candidate)
            except Exception as exc:  # the changes themselves stay listed
                analysing = False
                notes.append(f"contacts not analysed from {kind} {item['id']} on ({type(exc).__name__}: {exc})")
        items.append(entry)
    return {"schema": SCHEMA, "error": {"path": error.path, "reason": error.reason},
            "input_hashes": {"source": before["provenance"]["input_hashes"],
                             "result": after["provenance"]["input_hashes"]},
            "operation_basis": "compiled_patch" if rejection.compiled else "delta",
            "total_unexplained": len(found), "truncated": len(found) > len(items),
            "items": items, "analysis": {"status": "incomplete" if notes else "complete", "notes": notes}}


def _pictures(folder, geometry, items, clock, notes) -> list:
    """Up to PICTURES pictures centred on the first items, with every listed item still on the board and the
    footprints the first one touches or belongs to outlined, while time remains; notes get what was not drawn."""
    out, took = [], 0.0
    on_board = {x["id"] for kind in KINDS for x in geometry.get(kind, ())}
    marked = [item["id"] for item in items if item["id"] in on_board]
    formats = ["svg", "png"] if pcb_render.available_png_renderer() else ["svg"]
    for item in items:
        x0, y0, x1, y1 = item["bounds_mm"]
        for picture in out:
            wx0, wy0, wx1, wy1 = picture["window"]
            if wx0 <= x0 and wy0 <= y0 and x1 <= wx1 and y1 <= wy1 and set(item["layers"]) <= set(picture["layers"]):
                picture["items"].append(item["id"])
                break
        else:
            started = time.perf_counter()
            left = clock.deadline - started
            if len(out) == PICTURES:
                continue
            if left <= took:
                notes.append(f"time for {len(out)} of up to {PICTURES} pictures only")
                break
            half = max(4.0, (x1 - x0) / 2 + 2, (y1 - y0) / 2 + 2)
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            window, name = [cx - half, cy - half, cx + half, cy + half], f"picture-{len(out) + 1}"
            present = {fp["ref"] for fp in geometry["footprints"]}
            touched = {c["ref"] for c in item["contacts"] or ()} | {(item["footprint"] or {}).get("ref")}
            refs = sorted(touched & present)
            (folder / name).mkdir()
            result = pcb_render.render(geometry, fills="saved", px_per_mm=400 / half, out_dir=folder / name,
                                       formats=formats, window=window, layers=item["layers"] or None,
                                       highlight_refs=refs or None,
                                       highlight={"ids": marked} if marked else None, budgets=Budgets(timeout_s=left))
            data = result["data"] or {"highlighted": (), "highlight": None, "files": ()}
            out.append({"items": [item["id"]], "window": window, "layers": item["layers"],
                        "highlighted": sorted({h["ref"] for h in data["highlighted"]}),
                        "outlined_items": (data["highlight"] or {"ids": []})["ids"],
                        "completeness": result["completeness"], "errors": result["errors"],
                        "files": [f"{name}/{f['name']}" for f in data["files"]]})
            if not result["ok"]:
                notes.append(f"{name} was not drawn ({'; '.join(e['reason'] for e in result['errors'])})")
            took = time.perf_counter() - started
    return out


def _line(item) -> str:
    def net(name):
        return "none" if name is None else name or "(no net)"

    def at(point):
        return f"({point[0]:.3f}, {point[1]:.3f})"
    place = f"{at(item['start'])}-{at(item['end'])}" if "start" in item else at(item["position_mm"])
    name = item["kind"].rstrip("s")
    if item["footprint"]:
        name += f" {item['footprint']['ref']}" + (f".{item['pad_number']}" if item["pad_number"] else "")
    before, after = item["net"]["before"], item["net"]["after"]
    what = [f"net {net(before)} -> {net(after)}"] if before != after else []
    what += [c["field"] or c["reason"] for c in item["changes"] if c["field"] != "net" or before == after]
    span = "..".join(dict.fromkeys((*item["layers"][:1], *item["layers"][-1:])))
    text = f"{name} {item['id']} at {place} {span}: {', '.join(what)}"
    if touched := [c for c in item["contacts"] or () if c["basis"] == "connected_component"]:
        shown = ", ".join(f"{c['ref']}.{c['pad']}" for c in touched[:3])
        more = item["contact_count"] - min(3, len(touched))
        text += f"; connected to {shown}" + (f" and {more} more" if more else "")
    if item["implicated"]:
        first = item["implicated"][0]
        pad = next((f" on {c['ref']}.{c['pad']}" for c in item["contacts"] or ()
                    if c["id"].lower() == first["through"]["id"]), "")
        text += (f"; implicated: /operations/{first['operation_index']} {first['op']}{pad}"
                 + (" (nearest only)" if first["certainty"] == "nearest_only" else ""))
    return core.visible(text)


def diagnose(run, error, *, timeout_s):
    """Write the diagnosis of `error` (a BuildError with its rejection); its path and short lines for stderr."""
    clock = Clock(time.perf_counter(), Budgets(timeout_s=timeout_s))
    result = explain(error.rejection, error, clock=clock)
    items, notes = result["items"], result["analysis"]["notes"]
    folder = pcb_io.allocate_output(run, "build-diagnosis")
    try:
        result["pictures"] = _pictures(folder, error.rejection.after, items, clock, notes)
    except Exception as exc:
        result["pictures"] = []
        notes.append(f"no pictures ({type(exc).__name__}: {exc})")
    if notes:
        result["analysis"]["status"] = "incomplete"
    path = folder / "diagnosis.json"
    core.write_json(path, result)
    lines = [_line(item) for item in items[:LINES]]
    lines.append((f"{result['total_unexplained']} unexplained changes, {len(lines)} shown; " if items else "")
                 + f"diagnosis: {path}" + (f" (incomplete: {'; '.join(notes)})" if notes else ""))
    return path, lines
