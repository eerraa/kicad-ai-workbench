"""Advisory pin, matrix-cell and LED-order assignment on an unrouted length estimate (diagnostic; `kai pcb assign`).

Public API (CLI wiring: pcb.py):
  validate_spec(spec) -> spec                     kai.pin-assignment/1; contradictions and unknown fields are refused
  check_run(run, spec) -> (critical nets, sha256) the spec binds the current work/ board, project, rules and sheets
  assign(geometry, spec, *, critical, critical_sha256, budgets=Budgets()) -> P1 envelope, kai.pin-assignment-result/1
  edit_report(run, label) -> the kai edit report of the copy as it is now, or as it was applied
  check_edit(result, candidate, report) -> P1 envelope, kai.pin-assignment-check/1: is the edit the candidate?

Nothing is written to a schematic, a board or firmware, and no candidate is called best.

Spec (matrix and chain are optional, every other field is required):
  input_hashes      {board, project, rules, sheets: {path below work/: SHA-256 of every schematic sheet}}
  controller        reference of the controller
  signals           [{net, pads: [eligible pad numbers], needs: [tags]}]
  pin_capabilities  {pad number: [tags]}; kai never infers a capability from a pin name
  hold              "cells": keys keep their logical cells, the firmware GPIO order may change
                    "pins":  signals keep their pads, logical cells may change
                    "none":  both may change. The owner decides per project, so there is no default
  shared_with       other boards using the same firmware profile; when any, only hold "pins" is accepted
  matrix            {rows: [net], columns: [net], rows_may_change, cells: [{switches: [ref], diode: ref, row, column,
                    fixed}], free_cells: [{row, column}]}. List order is the firmware index. Switches listed together
                    are alternates of one key and move together with its diode. A cell not listed is never used
  chain             {leds: [ref in current order], din, dout: pad numbers, first_fixed, last_fixed}
  fixed_refs        other parts on these nets; their pads keep their net
  weights           {crossing_mm, changed_cell_mm}: search cost of one escape crossing and of one changed key, in mm
  seed, iterations, runs   annealing seed (one more per run), steps per run and number of runs

Preflight lists its findings, reports incomplete and computes nothing on: a missing, ambiguous or ineligible pad, a pad
carrying an undeclared net, an undeclared part on a declared net, a key that is not switch-diode between its row and
column, a free cell that fixed_refs parts already join, a chain that differs from the board, and a critical net, locked
copper or zone on a net that may change, the present net of a free controller pad included.

Model: a net is the octilinear spanning tree over its pad anchors; an escape is the straight line from the controller
pad to the nearest other pad of its net. Pin order alone is a linear assignment (Hungarian, exact for the length term).
Cells, and pins when crossings have a weight, use seeded annealing. LED order is an open path: exact dynamic
programming up to EXACT_LEDS, 2-opt above. Pin and cell candidates keep the LED order; the LED candidate keeps both.
"""
from __future__ import annotations

from collections import Counter
import math
import random

from .pcb_contract import (ContractError, _bool, _choice, _cross, _list, _number, _object, _sha256, _text,
                           validate_hashes)
from .pcb_query import Budgets, Incomplete, check_budgets, content_hash, execute, load

SCHEMA = "kai.pin-assignment/1"
VERSION = "kai.pin-assignment-result/1"
CHECK_VERSION = "kai.pin-assignment-check/1"
LABEL = "estimate, unrouted"
HOLDS = ("cells", "pins", "none")
MAX_ITERATIONS, MAX_RUNS, EXACT_LEDS = 200_000, 10, 12
_TIE_MM = 1e-6  # search cost of any change, so that an equal estimate keeps the current assignment
REVIEW = ("keymap of every layer", "physical layout file", "saved user bindings", "wake sources",
          "LED index and geometry order")
LIMITATIONS = (
    "Spanning trees over pad anchors ignore obstacles, layers, vias, widths and rule areas; no route is implied.",
    "Pad nets come from the board. The sheets are bound by hash only; `kai drc` checks schematic parity.",
    "Pin capabilities, wake behaviour and key ghosting are as declared, not checked.",
    "Symbol fields, silkscreen and net names that repeat a pin, cell or LED index are not checked.",
)


# ------------------------------------------------------------------ specification

def _names(value, path):
    for i, name in enumerate(_list(value, path)):
        _text(name, f"{path}/{i}")
    if len(set(value)) != len(value):
        raise ContractError(path, "duplicate entry")


def _integer(value, path, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ContractError(path, f"expected an integer from {low} to {high}")


def _roles(spec):
    """{reference: (role, index)}; a reference with two roles is refused."""
    entries = [("/spec/controller", spec["controller"], ("controller", 0))]
    for i, cell in enumerate(spec.get("matrix", {}).get("cells", ())):
        entries += [(f"/spec/matrix/cells/{i}", ref, ("key", i)) for ref in (*cell["switches"], cell["diode"])]
    leds = spec["chain"]["leds"] if "chain" in spec else ()
    entries += [(f"/spec/chain/leds/{i}", ref, ("led", i)) for i, ref in enumerate(leds)]
    entries += [(f"/spec/fixed_refs/{i}", ref, ("fixed", i)) for i, ref in enumerate(spec["fixed_refs"])]
    roles = {}
    for path, ref, role in entries:
        if ref in roles:
            raise ContractError(path, f"{ref} is declared twice")
        roles[ref] = role
    return roles


def _validate_matrix(matrix, nets):
    path = "/spec/matrix"
    _object(matrix, path, ("rows", "columns", "rows_may_change", "cells", "free_cells"))
    for axis in ("rows", "columns"):
        _names(matrix[axis], f"{path}/{axis}")
        for i, net in enumerate(matrix[axis]):
            if net not in nets:
                raise ContractError(f"{path}/{axis}/{i}", f"{net} is not a declared signal")
    if both := set(matrix["rows"]) & set(matrix["columns"]):
        raise ContractError(path + "/columns", f"{min(both)} is also a row")
    _bool(matrix["rows_may_change"], path + "/rows_may_change")
    seen = set()
    for kind, fields in (("cells", ("switches", "diode", "row", "column", "fixed")), ("free_cells", ("row", "column"))):
        for i, cell in enumerate(_list(matrix[kind], f"{path}/{kind}")):
            p = f"{path}/{kind}/{i}"
            _object(cell, p, fields)
            _choice(cell["row"], p + "/row", matrix["rows"])
            _choice(cell["column"], p + "/column", matrix["columns"])
            if kind == "cells":
                _names(cell["switches"], p + "/switches")
                if not cell["switches"]:
                    raise ContractError(p + "/switches", "expected at least one switch")
                _text(cell["diode"], p + "/diode")
                _bool(cell["fixed"], p + "/fixed")
            if (cell["row"], cell["column"]) in seen:
                raise ContractError(p, f"duplicate cell {cell['row']}/{cell['column']}; "
                                       "list alternate switches together")
            seen.add((cell["row"], cell["column"]))


def validate_spec(spec):
    """Everything the specification alone decides; geometry-dependent checks are assign's preflight."""
    _object(spec, "/spec", ("schema", "input_hashes", "controller", "signals", "pin_capabilities", "hold",
                            "shared_with", "fixed_refs", "weights", "seed", "iterations", "runs"), ("matrix", "chain"))
    _choice(spec["schema"], "/spec/schema", (SCHEMA,))
    hashes = spec["input_hashes"]
    _object(hashes, "/spec/input_hashes", ("board", "project", "rules", "sheets"))
    validate_hashes(_triple(spec), "/spec/input_hashes")
    if not isinstance(hashes["sheets"], dict) or not hashes["sheets"]:
        raise ContractError("/spec/input_hashes/sheets", "expected the SHA-256 of every schematic sheet")
    for name, digest in hashes["sheets"].items():
        _sha256(digest, f"/spec/input_hashes/sheets/{name}")
    _text(spec["controller"], "/spec/controller")
    nets = set()
    for i, signal in enumerate(_list(spec["signals"], "/spec/signals")):
        path = f"/spec/signals/{i}"
        _object(signal, path, ("net", "pads", "needs"))
        _text(signal["net"], path + "/net")
        for key in ("pads", "needs"):
            _names(signal[key], f"{path}/{key}")
        if signal["net"] in nets:
            raise ContractError(path + "/net", f"{signal['net']} is declared twice")
        nets.add(signal["net"])
    if not isinstance(spec["pin_capabilities"], dict):
        raise ContractError("/spec/pin_capabilities", "expected {pad number: [tags]}")
    for number, tags in spec["pin_capabilities"].items():
        _names(tags, f"/spec/pin_capabilities/{number}")
    _choice(spec["hold"], "/spec/hold", HOLDS)
    _names(spec["shared_with"], "/spec/shared_with")
    if spec["shared_with"] and spec["hold"] != "pins":
        raise ContractError("/spec/shared_with", "a GPIO-order change cannot be proposed for one board of a shared "
                                                 f"firmware profile ({', '.join(spec['shared_with'])}); hold \"pins\"")
    _names(spec["fixed_refs"], "/spec/fixed_refs")
    _object(spec["weights"], "/spec/weights", ("crossing_mm", "changed_cell_mm"))
    for key, value in spec["weights"].items():
        _number(value, "/spec/weights/" + key, minimum=0)
    _integer(spec["seed"], "/spec/seed", 0, 2**32 - 1)
    _integer(spec["iterations"], "/spec/iterations", 1, MAX_ITERATIONS)
    _integer(spec["runs"], "/spec/runs", 1, MAX_RUNS)
    if "matrix" in spec:
        _validate_matrix(spec["matrix"], nets)
    if "chain" in spec:
        chain = spec["chain"]
        _object(chain, "/spec/chain", ("leds", "din", "dout", "first_fixed", "last_fixed"))
        _names(chain["leds"], "/spec/chain/leds")
        if len(chain["leds"]) < 2:
            raise ContractError("/spec/chain/leds", "expected at least two LEDs")
        for key in ("din", "dout"):
            _text(chain[key], "/spec/chain/" + key)
        if chain["din"] == chain["dout"]:
            raise ContractError("/spec/chain/dout", "DIN and DOUT are the same pad")
        for key in ("first_fixed", "last_fixed"):
            _bool(chain[key], "/spec/chain/" + key)
    _roles(spec)
    return spec


def _triple(spec):
    return {key: spec["input_hashes"][key] for key in ("board", "project", "rules")}


def check_run(run, spec):
    """Refuse a spec that does not bind the current work/ inputs; return the reviewed critical nets and their hash."""
    from . import check_inputs, pcb_io
    from .pcb_experiment import reviewed_critical_nets
    pcb_io.check_input_hashes(run, pcb_io.resolve_board(run), _triple(spec))
    manifest = check_inputs.run_manifest(run, "netlist")
    if manifest["unbound"]:
        raise ContractError("/input_hashes/sheets", "cannot read {input}: {reason}".format(**manifest["unbound"][0]))
    current = {name: digest for name, digest in manifest["files"].items() if name.endswith(".kicad_sch")}
    bound = {name: digest.lower() for name, digest in spec["input_hashes"]["sheets"].items()}
    if stale := sorted(name for name in current.keys() | bound.keys()
                       if current.get(name) is None or current.get(name) != bound.get(name)):
        raise ContractError("/input_hashes/sheets", "stale, missing or unlisted sheet: " + ", ".join(stale))
    return reviewed_critical_nets(run)


# ------------------------------------------------------------------ board model and preflight

def _unconnected(net):
    return not net or net.startswith("unconnected-")


def _octile(a, b):
    dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
    return max(dx, dy) + (math.sqrt(2) - 1) * min(dx, dy)


class _Model:
    """The declared nets of one board. State: pins {signal: pad number}, place [(row, column) per key], LED order."""

    def __init__(self, geometry, spec, critical, findings):
        self.spec, self.findings = spec, findings
        self.signals = [s["net"] for s in spec["signals"]]
        self.matrix = spec.get("matrix") or {"rows": [], "columns": [], "rows_may_change": False, "cells": [],
                                             "free_cells": []}
        self.cells, self.chain, self.roles = self.matrix["cells"], spec.get("chain"), _roles(spec)
        self.start = [(c["row"], c["column"]) for c in self.cells]
        self.positions = self.start + [(c["row"], c["column"]) for c in self.matrix["free_cells"]]
        self.on_net = {net: [p for p in self.positions if net in p] for net in self.signals}
        self._read_pads(geometry)
        self._halt()
        self.pins, self.eligible = {}, {}
        for i, signal in enumerate(spec["signals"]):
            self._read_signal(f"/spec/signals/{i}", signal)
        for number in spec["pin_capabilities"]:
            if not self.at(spec["controller"], number):
                self.block(f"/spec/pin_capabilities/{number}", "the controller has no such pad")
        self.key_points = [self._read_key(f"/spec/matrix/cells/{i}", cell) for i, cell in enumerate(self.cells)]
        self.head = self.tail = None
        if self.chain:
            self._read_chain()
        self._halt()
        self._check_members()
        self._check_free_cells()
        self.movable_keys = [i for i, c in enumerate(self.cells) if spec["hold"] != "cells" and not c["fixed"]]
        if len(self.movable_keys) + len(self.matrix["free_cells"]) < 2:
            self.movable_keys = []
        self._check_changeable(geometry, critical)
        self._halt()
        self.fixed = {net: [i for i in self.by_net[net] if self.roles[self.pads[i]["ref"]][0] == "fixed"]
                      for net in {*self.signals, *filter(None, (self.head, self.tail))}}
        self.pin_point = {self.pads[i]["number"]: i for i in self.by_ref[spec["controller"]]}
        self.distance = [[_octile(a["pos"], b["pos"]) for b in self.pads] for a in self.pads]

    def block(self, path, reason):
        self.findings.append({"path": path, "reason": reason})

    def _halt(self):
        if self.findings:
            raise Incomplete("/preflight", "the declared constraints do not fit the board")

    def _read_pads(self, geometry):
        """Copper pads of the declared parts, plus every pad sharing a net with them (only named in findings)."""
        owners = {fp["id"].lower(): fp["ref"] for fp in geometry["footprints"]}
        count = Counter(owners.values())
        for ref in self.roles:
            if count[ref] != 1:
                self.block("/spec", f"expected one footprint {ref} on the board, found {count[ref]}")
        self.where = {fp["ref"]: fp["pos"] for fp in geometry["footprints"]}
        self.pads, self.by_net, self.by_ref, self.others = [], {}, {}, {}
        for pad in sorted(geometry["pads"], key=lambda p: p["id"].lower()):
            ref = owners[pad["footprint"].lower()]
            if ref not in self.roles:
                self.others.setdefault(pad["net"], []).append(f"{ref}.{pad['number']}")
                continue
            for index, key in ((self.by_net, pad["net"]), (self.by_ref, ref)):
                index.setdefault(key, []).append(len(self.pads))
            self.pads.append({"ref": ref, **{key: pad[key] for key in ("id", "number", "net", "pos")}})

    def at(self, ref, number):
        return [i for i in self.by_ref.get(ref, ()) if self.pads[i]["number"] == number]

    def _read_signal(self, path, signal):
        net, controller, capabilities = signal["net"], self.spec["controller"], self.spec["pin_capabilities"]
        current = [self.pads[i]["number"] for i in self.by_net.get(net, ()) if self.pads[i]["ref"] == controller]
        if len(current) != 1:
            return self.block(path + "/net", f"expected one {controller} pad on {net}, found {len(current)}")
        eligible = [n for n in signal["pads"] if set(signal["needs"]) <= set(capabilities.get(n, ()))]
        if current[0] not in eligible:
            self.block(path + "/pads", f"the current pad {current[0]} of {net} is not eligible")
        for number in signal["pads"]:
            found = self.at(controller, number)
            if len(found) != 1:
                self.block(path + "/pads", f"expected one pad {controller}.{number}, found {len(found)}")
            elif not _unconnected(other := self.pads[found[0]]["net"]) and other not in self.signals:
                self.block(path + "/pads", f"{controller}.{number} carries the undeclared net {other}")
        self.pins[net] = current[0]
        self.eligible[net] = eligible if self.spec["hold"] != "pins" else current

    def _read_key(self, path, cell):
        """(row pads, column pads) of one key, whose switches each join its diode on a net of their own."""
        line = {cell["row"], cell["column"]}
        nets = {ref: {self.pads[i]["net"] for i in self.by_ref.get(ref, ())}
                for ref in (*cell["switches"], cell["diode"])}
        diode = nets.pop(cell["diode"])
        inner = {n for n in diode - line if not _unconnected(n)}
        if len(diode & line) != 1 or any(n & line != line - diode or not n & inner for n in nets.values()):
            self.block(path, f"{', '.join(cell['switches'])} and {cell['diode']} do not join "
                             f"{cell['row']} and {cell['column']} through the diode")
            return [], []
        group = {*cell["switches"], cell["diode"]}
        for net in sorted(inner):
            foreign = [self._name(i) for i in self.by_net[net]
                       if self.pads[i]["ref"] not in group and self.roles[self.pads[i]["ref"]][0] != "fixed"]
            foreign += self.others.get(net, [])
            if foreign:
                self.block(path, f"{net} includes undeclared pads: {', '.join(foreign)}")
        return tuple([i for i in self.by_net[net] if self.pads[i]["ref"] in group]
                     for net in (cell["row"], cell["column"]))

    def _read_chain(self):
        self.din, self.dout = [], []
        for i, ref in enumerate(self.chain["leds"]):
            for number, out in ((self.chain["din"], self.din), (self.chain["dout"], self.dout)):
                found = self.at(ref, number)
                if len(found) != 1:
                    return self.block(f"/spec/chain/leds/{i}", f"expected one pad {ref}.{number}, found {len(found)}")
                out += found
        nets = [(self.pads[a]["net"], self.pads[b]["net"]) for a, b in zip(self.dout, self.din[1:])]
        for i, (a, b) in enumerate(nets):
            if a != b or _unconnected(a) or len(self.by_net[a]) + len(self.others.get(a, ())) != 2:
                self.block(f"/spec/chain/leds/{i + 1}", "not linked to the previous LED by a net of only these pads")
        self.links = [a for a, _ in nets]
        self.head, self.tail = self.pads[self.din[0]]["net"], self.pads[self.dout[-1]]["net"]
        if _unconnected(self.head):
            self.block("/spec/chain/leds/0", "the first LED has no data input net")
        if _unconnected(self.tail):
            self.tail = None

    def _name(self, i):
        return f"{self.pads[i]['ref']}.{self.pads[i]['number']}"

    def _check_members(self):
        """Every pad on an analysed net belongs to a declared part that may be there."""
        for net in dict.fromkeys([*self.signals, *filter(None, (self.head, self.tail))]):
            strangers = list(self.others.get(net, ()))
            for i in self.by_net[net]:
                role, index = self.roles[self.pads[i]["ref"]]
                if not (role in ("controller", "fixed") or (role == "key" and net in self.start[index])
                        or (role == "led" and ((net == self.head and i == self.din[0])
                                               or (net == self.tail and i == self.dout[-1])))):
                    strangers.append(self._name(i))
            if strangers:
                self.block("/spec", f"{net} includes undeclared pads: {', '.join(sorted(strangers))}")

    def _check_free_cells(self):
        """A key hidden in fixed_refs would share its cell with a key moved there."""
        def inner(line):
            refs = {self.pads[i]["ref"] for i in self.by_net[line]} - {self.spec["controller"]}
            return {net for net, pads in self.by_net.items() if net not in self.signals and net not in self.others
                    and not _unconnected(net) and refs & {self.pads[i]["ref"] for i in pads}
                    and all(self.roles[self.pads[i]["ref"]][0] == "fixed" for i in pads)}
        for i, cell in enumerate(self.matrix["free_cells"]):
            for net in sorted(inner(cell["row"]) & inner(cell["column"])):
                self.block(f"/spec/matrix/free_cells/{i}", f"{', '.join(self._name(p) for p in self.by_net[net])} "
                                                           f"join {cell['row']} and {cell['column']} through {net}")

    def _check_changeable(self, geometry, critical):
        nets = {net for net in self.signals if len(self.eligible[net]) > 1}
        numbers = {number for net in nets for number in self.eligible[net]}
        nets.update(pad["net"] for pad in self.pads if pad["ref"] == self.spec["controller"]
                    and pad["number"] in numbers and pad["net"] and _unconnected(pad["net"]))
        if self.movable_keys:
            nets.update(self.matrix["columns"], self.matrix["rows"] if self.matrix["rows_may_change"] else ())
        self.chain_moves = bool(self.chain) and (
            len(self.chain["leds"]) - self.chain["first_fixed"] - self.chain["last_fixed"] >= 2)
        if self.chain_moves:
            nets.update(self.links, () if self.chain["first_fixed"] else (self.head,),
                        () if self.chain["last_fixed"] or not self.tail else (self.tail,))
        if not nets:
            self.block("/spec/hold", "nothing may change under this hold and these constraints")
        for net in sorted(nets & set(critical)):
            self.block("/spec", f"{net} is a critical net")
        locked = {item["net"] for kind in ("tracks", "vias", "copper_graphics") for item in geometry.get(kind, ())
                  if item["locked"]}
        for net in sorted(nets & locked):
            self.block("/spec", f"{net} has locked copper")
        for net in sorted(nets & {z["net"] for z in geometry["zones"] if not z["rule_area"]}):
            self.block("/spec", f"{net} has a copper zone")

    # -------------------------------------------------------------- estimate

    def tree(self, points):
        """Length of the octilinear minimum spanning tree over pad indices (Prim)."""
        rest, total = points[1:], 0.0
        near = [self.distance[points[0]][j] for j in rest] if points else []
        while rest:
            k = min(range(len(near)), key=near.__getitem__)
            total += near.pop(k)
            row = self.distance[rest.pop(k)]
            near = [d if d < row[j] else row[j] for d, j in zip(near, rest)]
        return total

    def members(self, net, pins, keys, order=None):
        """Pads of a net, its controller pad first. keys: {(row, column): key index}."""
        points = [self.pin_point[pins[net]]] if net in pins else []
        points += self.fixed[net]
        for position in self.on_net.get(net, ()):
            if (k := keys.get(position)) is not None:
                points += self.key_points[k][position.index(net)]
        if self.chain:
            first, last = (order[0], order[-1]) if order else (0, -1)
            points += [self.din[first]] * (net == self.head) + [self.dout[last]] * (net == self.tail)
            if net not in pins:  # a chain end on a controller pad that is no declared signal
                points += [i for i in self.by_net[net] if self.pads[i]["ref"] == self.spec["controller"]]
        return points

    def escape(self, points):
        if len(points) < 2:
            return None
        row = self.distance[points[0]]
        return self.pads[points[0]]["pos"], self.pads[min(points[1:], key=row.__getitem__)]["pos"]

    def estimate(self, pins, place, order=None):
        """(terms without changes, {signal: mm}, [LED link mm])"""
        keys = {position: k for k, position in enumerate(place)}
        members = {net: self.members(net, pins, keys, order) for net in self.signals}
        nets = {net: self.tree(points) for net, points in members.items()}
        chain, links = None, []
        if self.chain:
            order = order or range(len(self.din))
            links = [self.distance[self.dout[a]][self.din[b]] for a, b in zip(order, order[1:])]
            chain = sum(links) + sum(self.tree(self.members(net, pins, keys, order))
                                     for net in (self.head, self.tail) if net and net not in nets)
        return {"length_mm": round(sum(nets.values()), 4), "chain_mm": None if chain is None else round(chain, 4),
                "escape_crossings": _crossings([self.escape(points) for points in members.values()])}, nets, links

    # -------------------------------------------------------------- result check

    def pad_nets(self, pins, place):
        """Pads whose net changes with pins and cells: [{id, ref, number, old, new}], null for no connection."""
        on_pin, out = {number: net for net, number in pins.items()}, []
        for pad in self.pads:
            role, k = self.roles[pad["ref"]]
            old = new = None if _unconnected(pad["net"]) else pad["net"]
            if role == "controller" and (old is None or old in pins):
                new = on_pin.get(pad["number"])
            elif role == "key" and old in self.start[k]:
                new = place[k][self.start[k].index(old)]
            if new != old:
                out.append({**{key: pad[key] for key in ("id", "ref", "number")}, "old": old, "new": new})
        return out

    def trace(self, changes):
        """(pins, place) read back from the pads after `changes`; refuses whatever the constraints do not allow."""
        nets = {pad["id"]: pad["net"] for pad in self.pads}
        nets.update({c["id"]: c["new"] for c in changes})
        pins, place = {}, []
        for net in self.signals:
            found = [pad["number"] for pad in self.pads
                     if pad["ref"] == self.spec["controller"] and nets[pad["id"]] == net]
            if len(found) != 1 or found[0] not in self.eligible[net]:
                raise ContractError("/candidates", f"{net} would be on controller pads {found}")
            pins[net] = found[0]
        for k, cell in enumerate(self.cells):
            on = {nets[self.pads[i]["id"]] for ref in (*cell["switches"], cell["diode"]) for i in self.by_ref[ref]}
            found = [p for p in self.positions if set(p) == on & {*self.matrix["rows"], *self.matrix["columns"]}]
            if len(found) != 1 or found[0] in place or (
                    found[0] != self.start[k] and (k not in self.movable_keys or (
                        found[0][0] != self.start[k][0] and not self.matrix["rows_may_change"]))):
                raise ContractError("/candidates", f"{', '.join(cell['switches'])} would be on cells {found}")
            place += found
        return pins, place


def _crossings(escapes):
    """Pairs of escape lines that properly cross (a shared or touching point does not count)."""
    lines = [e for e in escapes if e]
    return sum(_cross(a, b, c) * _cross(a, b, d) < 0 and _cross(c, d, a) * _cross(c, d, b) < 0
               for i, (a, b) in enumerate(lines) for c, d in lines[i + 1:])


# ------------------------------------------------------------------ solvers

def _hungarian(cost):
    """Column of each row in a minimum-cost assignment of an n x m matrix, n <= m (shortest augmenting paths)."""
    n, m = len(cost), len(cost[0])
    u, v, owner, way = [0.0] * (n + 1), [0.0] * (m + 1), [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        owner[0], j0 = i, 0
        low, used = [math.inf] * (m + 1), [False] * (m + 1)
        while owner[j0]:
            used[j0], row, delta, j1 = True, owner[j0], math.inf, 0
            for j in range(1, m + 1):
                if not used[j]:
                    reduced = cost[row - 1][j - 1] - u[row] - v[j]
                    if reduced < low[j]:
                        low[j], way[j] = reduced, j0
                    if low[j] < delta:
                        delta, j1 = low[j], j
            for j in range(m + 1):
                if used[j]:
                    u[owner[j]] += delta
                    v[j] -= delta
                else:
                    low[j] -= delta
            j0 = j1
        while j0:
            owner[j0] = owner[way[j0]]
            j0 = way[j0]
    columns = [0] * n
    for j in range(1, m + 1):
        if owner[j]:
            columns[owner[j] - 1] = j - 1
    return columns


def _pin_order(model):
    """Pins of the exact minimum total length with every key in its current cell."""
    numbers = sorted({n for pads in model.eligible.values() for n in pads})
    keys = {position: k for k, position in enumerate(model.start)}
    cost = [[model.tree(model.members(net, {net: n}, keys)) + _TIE_MM * (n != model.pins[net])
             if n in model.eligible[net] else math.inf for n in numbers] for net in model.signals]
    barrier = 1 + sum(max(c for c in row if c < math.inf) for row in cost)  # the current pins are always cheaper
    columns = _hungarian([[min(c, barrier) for c in row] for row in cost])
    return {net: numbers[j] for net, j in zip(model.signals, columns)}


class _Annealer:
    """One seeded run over pin swaps, key swaps and whole row or column exchanges."""

    def __init__(self, model, seed):
        self.model, self.random = model, random.Random(seed)
        self.pins, self.place = dict(model.pins), list(model.start)
        self.keys = {position: k for k, position in enumerate(self.place)}
        self.movable_pins = [net for net in model.signals if len(model.eligible[net]) > 1]
        self.movable_keys = set(model.movable_keys)
        self.lengths, self.escapes = {}, {}
        self._measure(model.signals)

    def _measure(self, nets):
        for net in nets:
            points = self.model.members(net, self.pins, self.keys)
            self.lengths[net], self.escapes[net] = self.model.tree(points), self.model.escape(points)

    def cost(self):
        weights, start = self.model.spec["weights"], self.model.start
        cells = sum(a != b for a, b in zip(self.place, start))
        pins = sum(self.pins[net] != self.model.pins[net] for net in self.movable_pins)
        crossings = _crossings(self.escapes.values()) if weights["crossing_mm"] else 0
        return (sum(self.lengths.values()) + weights["crossing_mm"] * crossings
                + weights["changed_cell_mm"] * cells + _TIE_MM * (pins + cells))

    def _pin_move(self):
        net = self.random.choice(self.movable_pins)
        number, old = self.random.choice(self.model.eligible[net]), self.pins[net]
        holder = next((n for n, p in self.pins.items() if p == number), None)
        if number == old or (holder and old not in self.model.eligible[holder]):
            return None
        return {net: number, **({holder: old} if holder else {})}, {}

    def _key_move(self):
        matrix = self.model.matrix
        if self.random.random() < 0.1:  # exchange two whole lines: single swaps rarely cross that barrier
            axis = 0 if matrix["rows_may_change"] and self.random.random() < 0.5 else 1
            lines = matrix[("rows", "columns")[axis]]
            if len(lines) < 2:
                return None
            exchange = dict(zip(pair := self.random.sample(lines, 2), pair[::-1]))
            moved = {k: tuple(exchange.get(n, n) if i == axis else n for i, n in enumerate(p))
                     for p, k in self.keys.items() if p[axis] in exchange}
        else:
            k = self.random.choice(self.model.movable_keys)
            here = self.place[k]
            target = self.random.choice([p for p in self.model.positions
                                         if matrix["rows_may_change"] or p[0] == here[0]])
            moved = {k: target}
            if (other := self.keys.get(target)) is not None:
                moved[other] = here
        if any(k not in self.movable_keys or p not in self.model.on_net[p[0]] for k, p in moved.items()):
            return None
        return ({}, moved) if any(self.place[k] != p for k, p in moved.items()) else None

    def _apply(self, pins, moved):
        """Apply a move and return its inverse."""
        undo = {net: self.pins[net] for net in pins}, {k: self.place[k] for k in moved}
        nets = {*pins, *(net for k, p in moved.items() for net in (*p, *self.place[k]))}
        self.pins.update(pins)
        for k in moved:
            del self.keys[self.place[k]]
        for k, position in moved.items():
            self.place[k] = position
            self.keys[position] = k
        self._measure([net for net in self.model.signals if net in nets])
        return undo

    def run(self, iterations, clock):
        cost = best = self.cost()
        state = dict(self.pins), list(self.place)
        hot = max(sum(self.lengths.values()) / (4 * len(self.lengths)), 1e-3)
        moves = [self._pin_move] * bool(self.movable_pins) + [self._key_move] * bool(self.movable_keys)
        for step in range(iterations):
            if step % 256 == 0:
                clock.check()
            move = self.random.choice(moves)()
            if move is None:
                continue
            undo = self._apply(*move)
            new = self.cost()
            if new <= cost or self.random.random() < math.exp((cost - new) / (hot * 1e-3 ** (step / iterations))):
                cost = new
                if cost < best - _TIE_MM / 2:
                    best, state = cost, (dict(self.pins), list(self.place))
            else:
                self._apply(*undo)
        return state


def _led_order(model, clock):
    """(method, LED indices) of the shortest open path found, starting from the current order."""
    chain, n = model.chain, len(model.din)
    step = [[model.distance[a][b] for b in model.din] for a in model.dout]
    keys = {position: k for k, position in enumerate(model.start)}

    head, tail = ([model.tree(model.members(net, model.pins, keys, [i])) if net else 0.0 for i in range(n)]
                  for net in (model.head, model.tail))

    def cost(order):
        return head[order[0]] + sum(step[a][b] for a, b in zip(order, order[1:])) + tail[order[-1]]
    if n <= EXACT_LEDS:
        method, order = "dynamic-programming", _shortest_path(step, head, tail, chain, clock)
    else:
        method, order = "2-opt", _two_opt(step, head, tail, chain, clock)
    return method, order if cost(order) < cost(range(n)) - _TIE_MM else list(range(n))


def _shortest_path(step, head, tail, chain, clock):
    n = len(step)
    full, last = (1 << n) - 1, n - 1
    best = [[math.inf] * n for _ in range(full + 1)]
    came = [[-1] * n for _ in range(full + 1)]
    for i in [0] if chain["first_fixed"] else range(n):
        best[1 << i][i] = head[i]
    for mask in range(1, full):
        if mask % 256 == 0:
            clock.check()
        for i in range(n):
            if best[mask][i] == math.inf:
                continue
            for j in range(n):
                there = mask | 1 << j
                if mask >> j & 1 or (chain["last_fixed"] and (j == last) != (there == full)):
                    continue
                if (cost := best[mask][i] + step[i][j]) < best[there][j]:
                    best[there][j], came[there][j] = cost, i
    i, mask, order = min(range(n), key=lambda i: best[full][i] + tail[i]), full, []
    while i >= 0:
        order.append(i)
        mask, i = mask ^ 1 << i, came[mask][i]
    return order[::-1]


def _two_opt(step, head, tail, chain, clock):
    n = len(step)
    order, low, high = list(range(n)), int(chain["first_fixed"]), n - int(chain["last_fixed"])
    improved = True
    while improved:
        improved = False
        for i in range(low, high - 1):
            clock.check()
            forward = backward = 0.0  # cost of order[i..j] as it is and reversed
            for j in range(i + 1, high):
                a, b = order[j - 1], order[j]
                forward, backward = forward + step[a][b], backward + step[b][a]
                first, before = order[i], order[i - 1]
                old = (head[first] if i == 0 else step[before][first]) + forward + (
                    tail[b] if j == n - 1 else step[b][order[j + 1]])
                new = (head[b] if i == 0 else step[before][b]) + backward + (
                    tail[first] if j == n - 1 else step[first][order[j + 1]])
                if new < old - _TIE_MM:
                    order[i:j + 1], improved = order[i:j + 1][::-1], True
                    break
    return order


# ------------------------------------------------------------------ result

def _candidate(model, method, seed, pins, place, order=None):
    """One proposal; its pins and key map are read back from the changed pads, not from the solver."""
    spec, matrix = model.spec, model.matrix
    changes = model.pad_nets(pins, place)
    pins, place = model.trace(changes)
    lines = {*matrix["rows"], *matrix["columns"]}
    relabelled = {model.pins[net] for net in lines}  # a pad without a row or column label has none to rename
    pin_changes = [{"net": s["net"], "old_pad": model.pins[s["net"]], "new_pad": pins[s["net"]], "needs": s["needs"],
                    "manual_schematic_edit_required": s["net"] not in lines or pins[s["net"]] not in relabelled}
                   for s in spec["signals"] if pins[s["net"]] != model.pins[s["net"]]]

    def cell(position):
        return {"row": position[0], "column": position[1], "row_index": matrix["rows"].index(position[0]),
                "column_index": matrix["columns"].index(position[1])}
    key_map = [{"switches": c["switches"], "diode": c["diode"], "pos": model.where[c["switches"][0]],
                "old": cell(old), "new": cell(new), "changed": old != new}
               for c, old, new in zip(model.cells, model.start, place)]
    leds = [] if order is None else [{"ref": model.chain["leds"][i], "old_index": i, "new_index": new}
                                     for new, i in enumerate(order) if i != new]
    terms, nets, links = model.estimate(pins, place, order)
    moved = sum(k["changed"] for k in key_map)
    terms.update(changed_pins=len(pin_changes), changed_cells=moved, changed_leds=len(leds))
    return {"method": method, "seed": seed, "label": LABEL, "terms": terms,
            "nets": {net: round(v, 4) for net, v in nets.items()},
            "pad_nets": changes if order is None else None,  # link nets are named by the edited schematic: led_links
            "key_map": key_map,
            "led_links": [] if order is None else [
                {"from": model._name(model.dout[a]), "to": model._name(model.din[b]), "length_mm": round(v, 4)}
                for a, b, v in zip(order, order[1:], links)],
            "manual_schematic_edit_required": bool(moved or leds or any(
                p["manual_schematic_edit_required"] for p in pin_changes)),
            "firmware_change": {"state": "proposal", "applied": False, "hold": spec["hold"], "pins": pin_changes,
                                "cells": [k for k in key_map if k["changed"]], "led_order": leds,
                                "shared_with": spec["shared_with"], "review": list(REVIEW)}}


def _solve(model, clock):
    """Distinct proposals, fewest changes first; the order is not a ranking."""
    spec, found = model.spec, {}
    movable_pins = any(len(pads) > 1 for pads in model.eligible.values())

    def add(method, seed, pins, place):
        state = tuple(pins[net] for net in model.signals), tuple(place)
        if state != (tuple(model.pins[net] for net in model.signals), tuple(model.start)):
            found.setdefault(state, (method, seed, pins, place))
    if movable_pins:
        add("hungarian", None, _pin_order(model), model.start)
    if model.movable_keys or (movable_pins and spec["weights"]["crossing_mm"]):
        for seed in range(spec["seed"], spec["seed"] + spec["runs"]):
            add("annealing", seed, *_Annealer(model, seed).run(spec["iterations"], clock))
    out = [_candidate(model, *entry) for entry in found.values()]
    if model.chain_moves:
        method, order = _led_order(model, clock)
        if order != list(range(len(order))):
            out.append(_candidate(model, method, None, model.pins, model.start, order))
    out.sort(key=lambda c: sum(c["terms"][k] for k in ("changed_pins", "changed_cells", "changed_leds")))
    return [{"id": f"P{i}", **c} for i, c in enumerate(out, 1)]


def assign(geometry, spec, *, critical, critical_sha256, budgets=Budgets()):
    """Estimate-only proposals for a validated spec; see the module docstring. critical: reviewed critical nets."""
    validate_spec(spec)
    findings = []

    def compute(clock, hashes, warnings):
        hashes.update({"spec": content_hash(spec), "critical_nets": critical_sha256})
        hashes.update({f"sheet/{name}": digest for name, digest in spec["input_hashes"]["sheets"].items()})
        g = load(geometry, "geometry", ("footprints", "pads", "tracks", "vias", "zones", "copper_graphics"),
                 hashes, budgets)
        bound, actual = ({k: v and v.lower() for k, v in h.items()}
                         for h in (_triple(spec), g["provenance"]["input_hashes"]))
        if bound != actual:
            raise ContractError("/spec/input_hashes", "the geometry was extracted from other inputs")
        if g["provenance"]["simulated_removals"]:
            raise ContractError("/geometry", "counterfactual geometry is not the board")
        model = _Model(g, spec, critical, findings)
        terms, nets, _ = model.estimate(model.pins, model.start)
        candidates = _solve(model, clock)
        if not candidates:
            warnings.append("no assignment with a lower estimated cost was found; this does not prove there is none")
        return {"label": LABEL, "diagnostic_only": True, "hold": spec["hold"],
                "summary": {"label": LABEL, "baseline": terms, "candidates": [
                    {k: c[k] for k in ("id", "method", "terms", "manual_schematic_edit_required")}
                    for c in candidates]},
                "baseline": {"terms": terms, "nets": {net: round(v, 4) for net, v in nets.items()}, "pins": model.pins},
                "eligible_pads": model.eligible, "candidates": candidates,
                "candidate_order": "fewest changes first, not a ranking", "limitations": list(LIMITATIONS)}

    result = execute(VERSION, __file__, {"spec": spec, "budgets": check_budgets(budgets)}, budgets, compute)
    if findings:
        result["errors"] = findings
    return result


# ------------------------------------------------------------------ check of a hand-edited schematic

def edit_report(run, label):
    """The saved report of `kai edit <run> <label> --check`; refused when the unapplied copy changed since."""
    from .core import read_json
    from .edit import _edit_root, tree_files, tree_hashes
    root = _edit_root(run, label)
    report = read_json(run.reports / f"edit-{label}.json")
    if not isinstance(report, dict):
        raise ContractError("/edit", f"no check report of {label}; run kai edit <run> {label} --check")
    if "applied" not in report and tree_hashes(tree_files(root, run.meta["copied_dirs"])) != report.get("copy_sha256"):
        raise ContractError("/edit", f"the edit copy {label} changed since its last check; check it again")
    if report.get("schematic_changed") and "schematic_diff" not in report:
        raise ContractError("/edit", f"the last check of {label} did not complete its schematic comparison")
    return report


def check_edit(result, candidate, report):
    """Compare the pins an edit reconnected with a candidate's pad_nets. A pin without a net is None on both sides."""
    if not isinstance(result, dict) or result.get("schema_version") != VERSION or not result.get("ok"):
        raise ContractError("/result", f"expected a complete {VERSION} result")
    found = {c["id"]: c for c in result["data"]["candidates"]}
    if candidate not in found:
        raise ContractError("/candidate", f"expected one of {', '.join(found) or 'none: the result has no candidate'}")
    if found[candidate]["pad_nets"] is None:
        raise ContractError("/candidate", "an LED order has no pad_nets: compare its led_links by hand")

    def compute(clock, hashes, warnings):
        hashes.update(result=content_hash(result), edit_report=content_hash(report))
        diff = report.get("schematic_diff") or {"pins_reconnected": {}}
        actual = {pin: {k: None if v[k] == "<NC>" else v[k] for k in ("old", "new")}
                  for pin, v in diff["pins_reconnected"].items()}
        expected = {}
        for pad in found[candidate]["pad_nets"]:
            pin, nets = f"{pad['ref']}.{pad['number']}", {"old": pad["old"], "new": pad["new"]}
            if expected.setdefault(pin, nets) != nets:
                raise ContractError("/candidate", f"{pin} names pads with different nets")
        rows = {"missing": [{"pin": p, **expected[p]} for p in sorted(expected.keys() - actual.keys())],
                "extra": [{"pin": p, **actual[p]} for p in sorted(actual.keys() - expected.keys())],
                "different": [{"pin": p, "expected": expected[p], "actual": actual[p]}
                              for p in sorted(expected.keys() & actual.keys()) if expected[p] != actual[p]]}
        parts = {k: diff.get("components_" + k) or [] for k in ("added", "removed", "changed")}
        return {"summary": {"state": "differs" if any(rows.values()) else "match", "candidate": candidate,
                            "edit": report["label"], "expected_pins": len(expected), "reconnected_pins": len(actual),
                            **{k: len(v) for k, v in rows.items()},
                            "components": {k: len(v) for k, v in parts.items()}},
                **rows, "components": parts, "diagnostic_only": True,
                "not_assessed": ["firmware, keymap and layout files: work through the candidate's review list",
                                 "the board: kai pcb sync and kai drc compare it with the schematic"]}
    return execute(CHECK_VERSION, __file__, {"candidate": candidate, "edit": report["label"]}, Budgets(), compute)
