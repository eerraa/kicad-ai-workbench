"""Pin, matrix-cell and LED-order proposals on a synthetic 3x4 matrix; optima are checked against brute force."""
import copy
from itertools import combinations, permutations, product
import json
import math
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import check_inputs, core, pcb_assign, pcb_io
from kai.edit import tree_files, tree_hashes
from kai.pcb_assign import assign, check_edit, check_run, validate_spec
from kai.pcb_contract import ContractError
from kai.pcb_query import Budgets
from test_pcb_cli import TempRun, changed, kai_pcb, tree
from test_pcb_query import footprint, pad, rect, seg, uid, zone

ROWS, COLUMNS = ["R0", "R1", "R2"], ["C0", "C1", "C2", "C3"]
FREE = "unconnected-(U1-Pad{})"
KEYS = [(r, c) for r in range(3) for c in range(4) if (r, c) != (2, 3)]  # R2/C3 is free


class Board:
    def __init__(self):
        self.n, self.footprints, self.pads = 0x1000, [], []

    def part(self, ref, x, y, *pads):
        """pads: (number, net, dx, dy)."""
        self.n += 1
        fid = uid(self.n)
        self.footprints.append(footprint(fid, ref, (x, y), "F", rect(x - 1, y - 1, x + 1, y + 1)))
        for number, net, dx, dy in pads:
            self.n += 1
            px, py = x + dx, y + dy
            self.pads.append(pad(self.n, fid, number, net, (px, py),
                                 {"F.Cu": [rect(px - .3, py - .3, px + .3, py + .3)]}))

    def geometry(self, **extra):
        nets = sorted({p["net"] for p in self.pads} | {""})
        return {"schema": "kai.pcb-geometry/1",
                "provenance": {"input_hashes": {"board": "a" * 64, "project": "b" * 64, "rules": None},
                               "kicad_version": "synthetic", "tolerance": 0.001, "fill_mode": "both",
                               "simulated_removals": []},
                "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
                "layers": ["F.Cu", "B.Cu"], "nets": nets, "outline": [rect(-20, -20, 200, 200)],
                "footprints": self.footprints, "pads": self.pads, "non_copper_pads": [], "tracks": [], "vias": [],
                "zones": [], "copper_graphics": [], "unsupported": [], **extra}


def matrix_board(leds=0):
    """U1 pads 1-12 along y=0: columns and rows shuffled, 8-10 free, 11 LED data, 12 ground. SW1-SW11 with
    diodes D1-D11 on a 19 mm grid, whose columns run diagonally; SW1B is an alternate of SW1. TP1 sits on C0."""
    b = Board()
    pins = ["C3", "R2", "C0", "R0", "C2", "C1", "R1", FREE.format(8), FREE.format(9), FREE.format(10), "LED", "GND"]
    b.part("U1", 40, 0, *((str(i + 1), net, 2.0 * i, 0.4 * (i % 3)) for i, net in enumerate(pins)))
    for k, (r, c) in enumerate(KEYS, 1):
        x, y = 20 + 19 * ((c + r) % 4), 20 + 19 * r + c
        b.part(f"SW{k}", x, y, ("1", COLUMNS[c], -3, 0), ("2", f"Net-(D{k}-A)", 3, 1))
        b.part(f"D{k}", x, y + 5, ("1", ROWS[r], -1, 0), ("2", f"Net-(D{k}-A)", 1, 0))
        if k == 1:
            b.part("SW1B", x + 1, y + 1, ("1", COLUMNS[c], -5, 0), ("2", "Net-(D1-A)", 5, 1))
    b.part("TP1", 90, 40, ("1", "C0", 0, 0))
    b.part("C9", 100, 0, ("1", "GND", 0, 0))
    places = [(20 + 17 * ((5 * i) % (leds or 1)), 90 + 11 * (i % 3)) for i in range(leds)]
    for i, (x, y) in enumerate(places):
        b.part(f"LED{i + 1}", x, y, ("4", "LED" if i == 0 else f"L{i}", -2, 0),
               ("2", f"L{i + 1}" if i < leds - 1 else "unconnected-(LED-DOUT)", 2, 1))
    return b


def spec(hold="cells", *, leds=0, crossing=0, cell=0, **changes):
    wake = {str(n): ["wake"] for n in (1, 3, 5, 6, 8, 9)}
    out = {
        "schema": "kai.pin-assignment/1",
        "input_hashes": {"board": "A" * 64, "project": "b" * 64, "rules": None,
                         "sheets": {"proj/p.kicad_sch": "d" * 64}},
        "controller": "U1",
        "signals": [{"net": n, "pads": [str(i) for i in range(1, 11)], "needs": ["wake"]} for n in COLUMNS]
        + [{"net": n, "pads": ["2", "4", "7", "10"], "needs": []} for n in ROWS]
        + [{"net": "LED", "pads": ["11"], "needs": []}],
        "pin_capabilities": wake, "hold": hold, "shared_with": [],
        "matrix": {"rows": list(ROWS), "columns": list(COLUMNS), "rows_may_change": False,
                   "cells": [{"switches": ["SW1", "SW1B"] if k == 1 else [f"SW{k}"], "diode": f"D{k}", "row": ROWS[r],
                              "column": COLUMNS[c], "fixed": False} for k, (r, c) in enumerate(KEYS, 1)],
                   "free_cells": [{"row": "R2", "column": "C3"}]},
        "fixed_refs": ["TP1"], "weights": {"crossing_mm": crossing, "changed_cell_mm": cell},
        "seed": 7, "iterations": 4000, "runs": 2}
    if leds:
        out["chain"] = {"leds": [f"LED{i + 1}" for i in range(leds)], "din": "4", "dout": "2",
                        "first_fixed": True, "last_fixed": False}
    return {**out, **changes}


def run(geometry, s, **kw):
    return assign(geometry, s, critical=kw.pop("critical", {}), critical_sha256="e" * 64, **kw)


def octile(a, b):
    dx, dy = sorted((abs(a[0] - b[0]), abs(a[1] - b[1])))
    return dy - dx + math.sqrt(2) * dx


def spanning(points):
    """Kruskal, independent of the module's Prim."""
    group, total = list(range(len(points))), 0.0
    for d, i, j in sorted((octile(points[i], points[j]), i, j) for i, j in combinations(range(len(points)), 2)):
        if group[i] != group[j]:
            total += d
            group = [group[i] if g == group[j] else g for g in group]
    return total


def rewired(geometry, candidate):
    """The geometry with the candidate's pad net changes applied."""
    g = copy.deepcopy(geometry)
    pads = {p["id"]: p for p in g["pads"]}
    for c in candidate["pad_nets"]:
        p = pads[c["id"]]
        assert (c["old"] or "") == ("" if p["net"].startswith("unconnected-") else p["net"])
        p["net"] = c["new"] or ""
    return g


def scan(geometry):
    """{switch: ((row pad, column pad), (row net, column net))}: what a matrix scan of these pads reads for a key."""
    ref = {f["id"]: f["ref"] for f in geometry["footprints"]}
    nets, on = {}, {}
    for p in geometry["pads"]:
        nets.setdefault(ref[p["footprint"]], set()).add(p["net"])
        if ref[p["footprint"]] == "U1":
            assert p["net"] not in on or not p["net"], "two controller pads on one net"
            on[p["net"]] = p["number"]
    out = {}
    for name, mine in nets.items():
        if name.startswith("SW"):
            column, = mine & set(COLUMNS)
            inner, = mine - {column}
            diode, = [r for r in nets if r.startswith("D") and inner in nets[r]]
            row, = nets[diode] - {inner}
            out[name] = (on[row], on[column]), (row, column)
    return out


class Proposals(unittest.TestCase):
    def check_candidate(self, geometry, s, candidate):
        """Constraints and the key map, read independently from the rewired pads."""
        before, after = scan(geometry), scan(rewired(geometry, candidate))
        named = {ref: k for k in candidate["key_map"] for ref in k["switches"]}
        self.assertEqual(set(named), set(before))
        for ref, k in named.items():
            for side, (_, (row, column)) in (("old", before[ref]), ("new", after[ref])):
                self.assertEqual(k[side], {"row": row, "column": column, "row_index": ROWS.index(row),
                                           "column_index": COLUMNS.index(column)}, ref)
            self.assertEqual(k["changed"], k["old"] != k["new"])
            self.assertEqual(k["old"]["row"], k["new"]["row"])
        cells = [(k["new"]["row"], k["new"]["column"]) for k in candidate["key_map"]]
        self.assertEqual(len(set(cells)), len(KEYS))
        self.assertEqual(after["SW1"][1], after["SW1B"][1])
        for (_, column_pad), _ in after.values():
            self.assertIn("wake", s["pin_capabilities"][column_pad])
        change = candidate["firmware_change"]
        self.assertEqual((change["state"], change["applied"]), ("proposal", False))
        self.assertEqual(change["cells"], [k for k in candidate["key_map"] if k["changed"]])
        self.assertEqual(candidate["terms"]["changed_cells"], len(change["cells"]))
        self.assertEqual(candidate["terms"]["changed_pins"], len(change["pins"]))
        return after

    def test_pin_order_equals_brute_force_and_keeps_every_logical_cell(self):
        g, s = matrix_board().geometry(), spec("cells")
        r = run(g, s)
        self.assertTrue(r["ok"], r["errors"])
        candidate, = r["data"]["candidates"]
        self.assertEqual((candidate["method"], candidate["label"]), ("hungarian", "estimate, unrouted"))
        u1 = {p["number"]: p["pos"] for p in g["pads"] if p["footprint"] == g["footprints"][0]["id"]}
        rest = {n: [p["pos"] for p in g["pads"] if p["net"] == n and p["footprint"] != g["footprints"][0]["id"]]
                for n in ROWS + COLUMNS + ["LED"]}

        def cheapest(nets, pads):
            cost = {(n, p): spanning([u1[p], *rest[n]]) for n in nets for p in pads}
            return min(sum(cost[n, p] for n, p in zip(nets, order)) for order in permutations(pads, len(nets)))
        optimum = cheapest(COLUMNS, "1 3 5 6 8 9".split()) + cheapest(ROWS, "2 4 7 10".split())
        self.assertAlmostEqual(candidate["terms"]["length_mm"], optimum, places=3)
        self.assertLess(optimum, r["data"]["baseline"]["terms"]["length_mm"] - 1)
        self.check_candidate(g, s, candidate)
        self.assertEqual(candidate["firmware_change"]["cells"], [])
        pins = {p["new_pad"]: p["manual_schematic_edit_required"] for p in candidate["firmware_change"]["pins"]}
        self.assertTrue({"8", "9", "10"} & set(pins) and set(pins) - {"8", "9", "10"})
        self.assertEqual(pins, {n: n in ("8", "9", "10") for n in pins})  # an unused pad has no label to rename
        self.assertTrue(candidate["manual_schematic_edit_required"])

    def test_swapping_row_and_column_pads_needs_no_manual_schematic_edit(self):
        s = spec("cells")
        for signal in s["signals"]:
            signal["pads"] = [n for n in signal["pads"] if n not in ("8", "9", "10")]
        candidate, = run(matrix_board().geometry(), s)["data"]["candidates"]
        self.assertTrue(candidate["firmware_change"]["pins"])
        self.assertFalse(candidate["manual_schematic_edit_required"])

    def test_cells_equal_brute_force_with_every_pin_held(self):
        g, s = matrix_board().geometry(), spec("pins", shared_with=["OTHER_HALF"])
        r = run(g, s)
        self.assertTrue(r["ok"], r["errors"])
        u1 = {p["net"]: p["pos"] for p in g["pads"] if p["footprint"] == g["footprints"][0]["id"]}
        owner = {f["id"]: f["ref"] for f in g["footprints"]}
        tp, = [p["pos"] for p in g["pads"] if owner[p["footprint"]] == "TP1"]
        pads = [[p["pos"] for p in g["pads"] if p["number"] == "1" and owner[p["footprint"]] in (f"SW{k}", f"SW{k}B")]
                for k in range(1, 12)] + [[]]  # the empty twelfth cell moves like a key
        lengths = {}
        for c, trio in product(range(4), product(range(4), repeat=3)):
            fixed = [u1[COLUMNS[c]]] + [tp] * (c == 0)
            lengths[c, trio] = spanning(fixed + [p for r, i in enumerate(trio) for p in pads[4 * r + i]])
        orders = list(permutations(range(4)))
        optimum = min(sum(lengths[c, (a[c], b[c], d[c])] for c in range(4)) for a, b, d in product(orders, repeat=3))
        rows = sum(v for net, v in r["data"]["baseline"]["nets"].items() if net in ROWS)
        best = min(c["terms"]["length_mm"] for c in r["data"]["candidates"])
        self.assertAlmostEqual(best, optimum + rows, places=2)
        for candidate in r["data"]["candidates"]:
            self.assertEqual(candidate["method"], "annealing")
            self.assertEqual(candidate["firmware_change"]["pins"], [])
            self.assertEqual(candidate["firmware_change"]["shared_with"], ["OTHER_HALF"])
            self.assertTrue(candidate["manual_schematic_edit_required"])
            before, after = scan(g), self.check_candidate(g, s, candidate)
            self.assertTrue(any(before[ref] != after[ref] for ref in before))

    def test_both_may_change_with_crossings_and_the_same_seed_repeats(self):
        g, s = matrix_board().geometry(), spec("none", crossing=5, cell=2)
        s["matrix"]["cells"][0]["fixed"] = True
        first, second = run(g, s), run(g, s)
        self.assertTrue(first["ok"], first["errors"])
        self.assertEqual(first["data"], second["data"])
        methods = [c["method"] for c in first["data"]["candidates"]]
        self.assertEqual(methods.count("hungarian"), 1)
        self.assertIn("annealing", methods)
        for candidate in first["data"]["candidates"]:
            self.assertEqual(self.check_candidate(g, s, candidate)["SW1"][1], ("R0", "C0"))
        self.assertNotIn("best", json.dumps(first["data"]))

    def test_rows_change_only_when_declared(self):
        g, s = matrix_board().geometry(), spec("pins")
        s["matrix"]["rows_may_change"] = True
        r = run(g, s)
        self.assertTrue(r["ok"], r["errors"])
        moved = [k for c in r["data"]["candidates"] for k in c["key_map"] if k["old"]["row"] != k["new"]["row"]]
        self.assertTrue(moved)
        for candidate in r["data"]["candidates"]:
            after = scan(rewired(g, candidate))
            for k in candidate["key_map"]:
                for ref in k["switches"]:
                    self.assertEqual(after[ref][1], (k["new"]["row"], k["new"]["column"]))
            self.assertEqual(len({after[k["switches"][0]][1] for k in candidate["key_map"]}), len(KEYS))
        self.assertIn("R1 has locked copper", [e["reason"] for e in run(matrix_board().geometry(
            tracks=[{**seg(1, (0, 0), (1, 0), "R1"), "locked": True}]), s)["errors"]])

    def test_escape_crossings_count_proper_crossings_only(self):
        a, b, c = ((0, 0), (4, 4)), ((0, 4), (4, 0)), ((0, 0), (0, 4))
        self.assertEqual(pcb_assign._crossings([a, b, None, c]), 1)

    def test_a_non_matrix_pin_change_needs_a_manual_schematic_edit(self):
        g, s = matrix_board().geometry(), spec("cells")
        s["signals"][-1].update(pads=["11", "10", "9"], needs=["pwm"])
        for signal in s["signals"][4:7]:
            signal["pads"].remove("10")
        s["pin_capabilities"].update({"10": ["pwm"], "11": ["pwm"]})
        s["fixed_refs"].append("C9")
        for p in g["pads"]:
            if p["net"] == "GND" and p["number"] == "1":
                p["net"], p["pos"] = "LED", [58, -1]
        r = run(g, s)
        self.assertTrue(r["ok"], r["errors"])
        candidate, = r["data"]["candidates"]
        by_net = {p["net"]: p for p in candidate["firmware_change"]["pins"]}
        self.assertEqual((by_net["LED"]["new_pad"], by_net["LED"]["manual_schematic_edit_required"]), ("10", True))
        self.assertTrue(all(p["manual_schematic_edit_required"] == (p["new_pad"] in ("8", "9", "11"))
                            for n, p in by_net.items() if n != "LED"))
        self.assertTrue(candidate["manual_schematic_edit_required"])

    def test_led_order_equals_brute_force_and_2_opt_only_shortens(self):
        for ends in product((True, False), repeat=2):
            with self.subTest(first_fixed=ends[0], last_fixed=ends[1]):
                g, s = matrix_board(6).geometry(), spec("pins", leds=6)
                s["chain"].update(first_fixed=ends[0], last_fixed=ends[1])
                for cell in s["matrix"]["cells"]:
                    cell["fixed"] = True
                r = run(g, s)
                self.assertTrue(r["ok"], r["errors"])
                owner = {f["id"]: f["ref"] for f in g["footprints"]}
                at = {(owner[p["footprint"]], p["number"]): p["pos"] for p in g["pads"]}

                def cost(order):
                    names = [f"LED{i + 1}" for i in order]
                    return octile(at["U1", "11"], at[names[0], "4"]) + sum(
                        octile(at[a, "2"], at[b, "4"]) for a, b in zip(names, names[1:]))
                optimum = min(cost(o) for o in permutations(range(6))
                              if (not ends[0] or o[0] == 0) and (not ends[1] or o[-1] == 5))
                candidate, = r["data"]["candidates"]
                terms = candidate["terms"]
                order = {i: i for i in range(6)}
                order.update({c["new_index"]: c["old_index"] for c in candidate["firmware_change"]["led_order"]})
                self.assertAlmostEqual(cost([order[i] for i in range(6)]), optimum, places=6)
                led = candidate["nets"]["LED"]
                self.assertAlmostEqual(terms["chain_mm"] + led, optimum, places=3)
                self.assertEqual(candidate["method"], "dynamic-programming")
                self.assertTrue(candidate["manual_schematic_edit_required"])
                self.assertEqual((terms["changed_pins"], terms["changed_cells"], candidate["pad_nets"]), (0, 0, None))
                links = {(k["from"], k["to"]) for k in candidate["led_links"]}
                self.assertEqual(links, {(f"LED{order[i] + 1}.2", f"LED{order[i + 1] + 1}.4") for i in range(5)})
        g, s = matrix_board(16).geometry(), spec("pins", leds=16)
        for cell in s["matrix"]["cells"]:
            cell["fixed"] = True
        r = run(g, s)
        candidate, = r["data"]["candidates"]
        self.assertEqual(candidate["method"], "2-opt")
        self.assertLess(candidate["terms"]["chain_mm"], r["data"]["baseline"]["terms"]["chain_mm"])
        self.assertNotIn("LED1", [c["ref"] for c in candidate["firmware_change"]["led_order"]])

    def test_a_chain_alone_needs_no_matrix_and_no_signal(self):
        g, s = matrix_board(5).geometry(), spec("pins", leds=5, signals=[], pin_capabilities={}, fixed_refs=[])
        del s["matrix"]
        s["chain"]["first_fixed"] = False
        r = run(g, s)
        self.assertTrue(r["ok"], r["errors"])
        candidate, = r["data"]["candidates"]
        self.assertEqual((candidate["key_map"], candidate["nets"], candidate["pad_nets"]), ([], {}, None))
        self.assertLess(candidate["terms"]["chain_mm"], r["data"]["baseline"]["terms"]["chain_mm"])

    def test_an_already_shortest_assignment_yields_no_candidate(self):
        g, s = matrix_board().geometry(), spec("cells")
        candidate, = run(g, s)["data"]["candidates"]
        g = rewired(g, candidate)
        g["nets"] = sorted({p["net"] for p in g["pads"]} | {""})
        r = run(g, s)
        self.assertTrue(r["ok"], r["errors"])
        self.assertEqual(r["data"]["candidates"], [])
        self.assertIn("does not prove", r["warnings"][0])

    def test_inputs_are_not_modified(self):
        g, s = matrix_board(3).geometry(), spec("none", leds=3)
        before = copy.deepcopy((g, s))
        run(g, s)
        self.assertEqual((g, s), before)

    def test_a_solver_result_outside_the_constraints_is_refused(self):
        g, s = matrix_board().geometry(), spec("cells")
        for wrong in ({"C0": "1"}, {"C0": "2", "R2": "3"}, {"C0": "10"}):  # shared pad, no wake tag, no wake tag
            with self.subTest(wrong=wrong), mock.patch.object(
                    pcb_assign, "_pin_order", lambda model, wrong=wrong: {**model.pins, **wrong}):
                r = run(g, s)
                self.assertEqual((r["ok"], r["completeness"], r["data"]), (False, "error", None))
                self.assertIn("controller pads", r["errors"][0]["reason"])
        s = spec("pins")
        for wrong in ([("R0", "C1")] * 2, [("R1", "C0"), ("R0", "C1")]):  # duplicate cell, row changed
            with self.subTest(wrong=wrong), mock.patch.object(
                    pcb_assign._Annealer, "run", lambda self, *_, wrong=wrong: (self.pins, wrong + self.place[2:])):
                r = run(g, s)
                self.assertEqual((r["ok"], r["data"]), (False, None))
                self.assertIn("would be on cells", r["errors"][0]["reason"])

    def test_time_budget_is_never_a_result(self):
        r = run(matrix_board().geometry(), spec("pins", iterations=200_000), budgets=Budgets(timeout_s=0.2))
        self.assertEqual((r["ok"], r["completeness"], r["data"]), (False, "timed_out", None))


class Preflight(unittest.TestCase):
    def refused(self, reason, *, geometry=None, hold="none", leds=0, critical=(), **changes):
        r = run(geometry or matrix_board(leds).geometry(), spec(hold, leds=leds, **changes), critical=critical)
        self.assertEqual((r["ok"], r["completeness"], r["data"]), (False, "incomplete", None))
        self.assertTrue(any(reason in e["reason"] for e in r["errors"]), r["errors"])
        return r

    def test_pins(self):
        s = spec()
        self.refused("current pad 3 of C0 is not eligible", pin_capabilities={**s["pin_capabilities"], "3": []})
        signals = copy.deepcopy(s["signals"])
        signals[4]["pads"].append("12")
        self.refused("U1.12 carries the undeclared net GND", signals=signals)
        signals[4]["pads"][-1] = "99"
        self.refused("expected one pad U1.99, found 0", signals=signals)
        self.refused("the controller has no such pad", pin_capabilities={**s["pin_capabilities"], "99": []})
        g = matrix_board().geometry()
        next(p for p in g["pads"] if p["net"] == FREE.format(8))["net"] = "C0"
        self.refused("expected one U1 pad on C0, found 2", geometry=g)

    def test_every_finding_is_listed(self):
        self.assertEqual(len(self.refused("undeclared", fixed_refs=[], matrix={
            **spec()["matrix"], "cells": spec()["matrix"]["cells"][1:]})["errors"]), 2)

    def test_parts_and_keys(self):
        self.refused("C0 includes undeclared pads: TP1.1", fixed_refs=[])
        self.refused("expected one footprint R99", fixed_refs=["TP1", "R99"])
        matrix = spec()["matrix"]
        matrix["cells"][0]["switches"] = ["SW1"]
        self.refused("Net-(D1-A) includes undeclared pads: SW1B.2", matrix=matrix)
        matrix = spec()["matrix"]
        matrix["cells"][0]["column"], matrix["cells"][1]["column"] = "C1", "C0"
        self.refused("do not join R0 and C1 through the diode", matrix=matrix)
        g = matrix_board().geometry()  # SW2 and SW3 share a diode net: neither can move alone
        for p in g["pads"]:
            if p["net"] == "Net-(D3-A)":
                p["net"] = "Net-(D2-A)"
        self.refused("Net-(D2-A) includes undeclared pads: SW3.2, D3.2", geometry=g)

    def test_a_free_cell_occupied_by_fixed_parts(self):
        s = spec("pins")
        key = s["matrix"]["cells"].pop(4)
        s["fixed_refs"] += [*key["switches"], key["diode"]]
        fixed = {"matrix": s["matrix"], "fixed_refs": s["fixed_refs"]}
        self.assertTrue(run(matrix_board().geometry(), spec("pins", **fixed))["ok"])  # not listed, so never used
        s["matrix"]["free_cells"].append({"row": key["row"], "column": key["column"]})
        r = self.refused("SW5.2, D5.2 join R1 and C0 through Net-(D5-A)", hold="pins", **fixed)
        self.assertEqual([e["path"] for e in r["errors"]], ["/spec/matrix/free_cells/1"])

    def test_critical_locked_and_zone_nets(self):
        self.refused("C1 is a critical net", critical={"C1": {}})
        self.assertTrue(run(matrix_board().geometry(), spec("pins"), critical={"GND": {}, "R1": {}})["ok"])
        locked = {**seg(1, (0, 0), (1, 0), "C2"), "locked": True}
        self.refused("C2 has locked copper", geometry=matrix_board().geometry(tracks=[locked]))
        free = matrix_board().geometry(tracks=[{**locked, "net": FREE.format(8)}])
        self.refused("unconnected-(U1-Pad8) has locked copper", geometry=free)
        self.assertTrue(run(free, spec("pins"))["ok"])
        s = spec("cells")  # R0 may name pad 11, but the LED data signal has no other pad and stays
        s["signals"][4]["pads"].append("11")
        self.assertTrue(run(matrix_board().geometry(), s, critical={"LED": {}})["ok"])
        area = zone(2, "C3", ["F.Cu"], rect(0, 0, 1, 1), {"F.Cu": []})
        self.refused("C3 has a copper zone", geometry=matrix_board().geometry(zones=[area]))

    def test_chain(self):
        g = matrix_board(4).geometry()
        order = spec(leds=4)["chain"]
        self.refused("not linked to the previous LED", leds=4,
                     chain={**order, "leds": ["LED2", "LED1", "LED3", "LED4"]})
        self.refused("expected one pad LED1.9, found 0", leds=4, chain={**order, "din": "9"})
        self.refused("L2 is a critical net", leds=4, critical={"L2": {}})
        self.refused("LED includes undeclared pads: LED1.4", geometry=g)

    def test_nothing_to_change_unsupported_and_foreign_geometry(self):
        matrix = spec()["matrix"]
        for cell in matrix["cells"]:
            cell["fixed"] = True
        self.refused("nothing may change", hold="pins", matrix=matrix)
        r = run(matrix_board().geometry(unsupported=[{"id": None, "kind": "pads", "reason": "odd"}]), spec())
        self.assertEqual((r["ok"], r["completeness"]), (False, "incomplete"))
        g = matrix_board().geometry()
        g["provenance"]["input_hashes"]["board"] = "f" * 64
        r = run(g, spec())
        self.assertEqual((r["ok"], r["errors"][0]["path"]), (False, "/spec/input_hashes"))
        g = matrix_board().geometry()
        g["provenance"]["simulated_removals"] = [uid(9)]
        self.assertFalse(run(g, spec())["ok"])


class Specification(unittest.TestCase):
    def test_refusals_name_the_field(self):
        def edit(path, value):
            s = spec("pins", leds=2)
            *parents, last = path
            at = s
            for key in parents:
                at = at[key]
            if value is None:
                del at[last]
            else:
                at[last] = value
            return s
        cells = ("matrix", "cells")
        for path, value, where in (
                (("hold",), None, "/spec/hold"), (("hold",), "gpio", "/spec/hold"),
                (("shared_with",), None, "/spec/shared_with"), (("winner",), True, "/spec/winner"),
                (("signals", 1, "net"), "C0", "/spec/signals/1/net"),
                (("signals", 0, "pads"), ["1", "1"], "/spec/signals/0/pads"),
                ((*cells, 1, "column"), "C0", "/spec/matrix/cells/1"),
                ((*cells, 1, "row"), "R9", "/spec/matrix/cells/1/row"),
                ((*cells, 1, "switches"), ["SW1"], "/spec/matrix/cells/1"),
                (("matrix", "free_cells", 0, "row"), "R0", "/spec/matrix/free_cells/0"),
                (("matrix", "rows", 0), "R9", "/spec/matrix/rows/0"),
                (("matrix", "columns", 0), "R0", "/spec/matrix/columns"),
                (("chain", "leds", 0), "SW2", "/spec/chain/leds/0"), (("chain", "dout"), "4", "/spec/chain/dout"),
                (("weights", "crossing_mm"), -1, "/spec/weights/crossing_mm"),
                (("iterations",), 10**9, "/spec/iterations"),
                (("runs",), True, "/spec/runs"), (("input_hashes", "sheets"), {}, "/spec/input_hashes/sheets")):
            with self.subTest(path=path, value=value), self.assertRaises(ContractError) as caught:
                validate_spec(edit(path, value))
            self.assertEqual(caught.exception.path, where)
        validate_spec(spec("pins", leds=2))

    def test_a_shared_firmware_profile_accepts_cell_changes_only(self):
        for hold in ("cells", "none"):
            with self.assertRaisesRegex(ContractError, "OTHER_HALF"):
                validate_spec(spec(hold, shared_with=["OTHER_HALF"]))
        validate_spec(spec("pins", shared_with=["OTHER_HALF"]))


class Command(TempRun, unittest.TestCase):
    def setUp(self):
        self.run = self.make_run()
        self.sheet = self.run.project_files("work")["sch"]
        self.sheet.write_text('(kicad_sch (version 20250114) (generator "kai"))', encoding="utf-8")
        self.critical = self.run.path / "critical-nets.json"
        self.critical.write_text('{"nets": {"GND": {}}}', encoding="utf-8")
        hashes = pcb_io.input_hashes(self.run, pcb_io.resolve_board(self.run))
        g = matrix_board().geometry()
        g["provenance"]["input_hashes"] = hashes
        self.spec = spec(input_hashes={**hashes, "sheets": {"proj/p.kicad_sch": core.sha256_file(self.sheet)}})
        self.write("g.json", g)
        self.write("assign.json", self.spec)

    def write(self, name, value):
        (self.run.path / "scratch" / name).write_text(json.dumps(value), encoding="utf-8")

    def call(self):
        return kai_pcb("assign", self.run.path, "--geometry", "scratch/g.json", "--spec", "scratch/assign.json")

    def test_one_json_summary_and_only_scratch_is_written(self):
        before = tree(self.run.path)
        code, out, err = self.call()
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertEqual(summary["schema_version"], "kai.pin-assignment-result/1")
        self.assertEqual(summary["summary"]["candidates"][0]["id"], "P1")
        self.assertEqual(summary["summary"]["label"], "estimate, unrouted")
        folder, = self.outputs(self.run, "assign")
        self.assertEqual([p for p in changed(before, tree(self.run.path)) if not p.startswith(".kai-lock")],
                         [(folder / "result.json").relative_to(self.run.path).as_posix()])

    def test_stale_inputs_and_unreviewed_critical_nets_are_refused_before_computing(self):
        def refused(reason):
            code, out, err = self.call()
            self.assertEqual((code, out), (2, ""))
            self.assertIn(reason, err)
            self.assertEqual(self.outputs(self.run, "assign"), [])
        text = self.critical.read_text(encoding="utf-8")
        self.critical.write_text('{"status": "PROPOSED", "nets": {}}', encoding="utf-8")
        refused("review critical-nets.json")
        self.critical.unlink()
        refused("cannot read critical nets")
        self.critical.write_text(text, encoding="utf-8")
        (self.sheet.parent / "extra.kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
        refused("proj/extra.kicad_sch")
        (self.sheet.parent / "extra.kicad_sch").unlink()
        with mock.patch.object(check_inputs, "run_manifest", return_value={
                "files": {}, "unbound": [{"input": "x", "reason": "UNC or device path: not touched"}]}):
            refused("cannot read x")
        board = pcb_io.resolve_board(self.run)
        board.write_text(board.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        refused("stale input hash")

    def test_check_run_returns_the_reviewed_nets(self):
        self.assertEqual(check_run(self.run, self.spec), ({"GND": {}}, core.sha256_file(self.critical)))


class EditCheck(TempRun, unittest.TestCase):
    """The first candidate of matrix_board() against the report of a schematic edit."""

    def setUp(self):
        self.result = run(matrix_board().geometry(), spec())
        self.candidate = self.result["data"]["candidates"][0]
        self.pins = {f"{p['ref']}.{p['number']}": {"old": p["old"] or "<NC>", "new": p["new"] or "<NC>"}
                     for p in self.candidate["pad_nets"]}
        self.assertGreaterEqual(len(self.pins), 2)

    def check(self, pins, **diff):
        report = {"label": "swap", "schematic_changed": True, "schematic_diff": {"pins_reconnected": pins, **diff}}
        result = check_edit(self.result, "P1", report)
        self.assertTrue(result["ok"], result["errors"])
        return result["data"]

    def test_the_chosen_permutation_matches(self):
        data = self.check(self.pins, components_changed={"R1": [{}, {}]})
        self.assertEqual((data["summary"]["state"], data["missing"], data["extra"], data["different"]),
                         ("match", [], [], []))
        self.assertEqual(data["summary"]["components"], {"added": 0, "removed": 0, "changed": 1})

    def test_missing_extra_and_different_pins_are_listed(self):
        first, second = sorted(self.pins)[:2]
        pins = {**self.pins, second: {**self.pins[second], "new": "<NC>"}, "R9.1": {"old": None, "new": "GND"}}
        del pins[first]
        data = self.check(pins)
        self.assertEqual(data["summary"]["state"], "differs")
        self.assertEqual(([r["pin"] for r in data["missing"]], data["extra"], [r["pin"] for r in data["different"]]),
                         ([first], [{"pin": "R9.1", "old": None, "new": "GND"}], [second]))
        self.assertIsNone(data["different"][0]["actual"]["new"])
        unchanged = check_edit(self.result, "P1", {"label": "swap", "schematic_changed": False})["data"]
        self.assertEqual(len(unchanged["missing"]), len(self.pins))

    def test_what_cannot_be_compared_is_refused(self):
        report = {"label": "swap", "schematic_changed": False}
        for result, candidate in (({}, "P1"), (self.result, "P99"), ({**self.result, "ok": False}, "P1")):
            with self.assertRaises(ContractError):
                check_edit(result, candidate, report)
        self.candidate["pad_nets"] = None
        with self.assertRaisesRegex(ContractError, "led_links"):
            check_edit(self.result, "P1", report)

    def test_the_command_reads_only_a_report_of_the_present_copy(self):
        kai_run = self.make_run()
        copied = kai_run.path / "scratch" / "edit" / "swap" / "proj" / "p.kicad_sch"
        copied.parent.mkdir(parents=True)
        copied.write_text("(kicad_sch)", encoding="utf-8")
        (kai_run.path / "scratch" / "assign.json").write_text(json.dumps(self.result), encoding="utf-8")
        report = kai_run.reports / "edit-swap.json"

        def call():
            return kai_pcb("assign-check", kai_run.path, "--result", "scratch/assign.json", "--candidate", "P1",
                           "--edit", "swap")
        self.assertEqual(call()[0], 2)  # never checked
        value = {"label": "swap", "schematic_changed": True, "schematic_diff": {"pins_reconnected": self.pins},
                 "copy_sha256": tree_hashes(tree_files(copied.parents[1], kai_run.meta["copied_dirs"]))}
        core.write_json(report, value)
        code, out, err = call()
        self.assertEqual((code, json.loads(out)["summary"]["state"]), (0, "match"), err)
        copied.write_text("(kicad_sch )", encoding="utf-8")
        code, out, err = call()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("changed since its last check", err)
        core.write_json(report, {**value, "applied": {}})  # work/ took the checked copy
        self.assertEqual(call()[0], 0)
        del value["schematic_diff"]
        core.write_json(report, {**value, "applied": {}})
        self.assertEqual(call()[0], 2)


if __name__ == "__main__":
    unittest.main()
