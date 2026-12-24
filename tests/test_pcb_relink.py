"""kai pcb relink: evidence for a missing schematic link, and its digest-bound repair on an edit copy."""
from __future__ import annotations

from collections import defaultdict
import copy
import json
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kai import core, library, pcb_build, pcb_io, pcb_relink, pcb_sync  # noqa: E402
from kai.kicad_backend import get_backend  # noqa: E402
from kai.pcb_build import BuildError, verify_sync_meta  # noqa: E402
from kai.pcb_contract import ContractError, validate_delta  # noqa: E402
from test_acceptance import FONT, kboard, kseg, uid  # noqa: E402
from test_pcb_build import tree  # noqa: E402
from test_phase2_sync_and_intent import (  # noqa: E402
    KICAD, PRO_TEXT, _board_fp, _lib_sym_dual, _lib_sym_r, _sch_doc, _sch_label, _sch_symbol, _synth_comp,
    _synth_fp_geom, _synth_fp_meta, _synth_geometry, _synth_pad, changed, leading_json, lib_files, make_project_run,
    non_side_changes, read_sync_meta, run_cli)

FP, OTHER = uid(0x101), uid(0x102)
PATH, UNIT_B = f"/{uid(0xA01)}", f"/{uid(0xA02)}"
NC = "unconnected-(U1-NC-Pad3)"


class Case:
    """One footprint U1 that lost its link: pin 1 on A, pin 2 on GND with two pads, pin 3 unused with two pads."""

    def __init__(self):
        rows = [("1", "A"), ("2", "GND"), ("2", "GND"), ("3", NC), ("3", NC + "_1"), ("", "")]
        self.pads = [{"id": uid(0x200 + i), "number": n, "net": net, "geometry": f"g{i}", "clearance": None}
                     for i, (n, net) in enumerate(rows)]
        self.fp = _synth_fp_meta(FP, "U1", pads=self.pads, fields={
            "MPN": {"id": uid(0x901), "text": "PART-1", "visible": True}})
        self.comp = _synth_comp("U1", kiid_paths=[PATH, UNIT_B], fields={"MPN": "PART-1", "LCSC": "C100"})
        self.comp.update(sheetname="/Sub/", sheetfile="sub.kicad_sch", unit_pins=["1", "2", "3"])
        self.comp["kiid_path"] = PATH  # KiCad links a multi-unit part by its first unit
        self.nl = {"components": [self.comp], "nets": [
            {"name": "A", "nodes": [{"ref": "U1", "pin": "1"}]},
            {"name": "GND", "nodes": [{"ref": "U1", "pin": "2"}]},
            {"name": NC, "nodes": [{"ref": "U1", "pin": "3", "type": "passive+no_connect"}]}]}
        self.instances = {"U1": [("1", PATH), ("2", UNIT_B)]}
        self.meta = {"footprints": [self.fp]}
        self.non_copper = set()

    def match(self):
        copper = [_synth_pad(p["id"], f["id"], p["number"], p["net"], i, 0) for f in self.meta["footprints"]
                  for i, p in enumerate(f["pads"]) if p["id"] not in self.non_copper]
        geometry = _synth_geometry([_synth_fp_geom(f["id"], f["ref"]) for f in self.meta["footprints"]], copper)
        return pcb_relink.match(self.nl, self.instances, geometry, self.meta)


def circuit(parts: dict, nets: list, lost, *, new=(), dropped=(), edited=None, revalued=()):
    """match() for a board whose schematic was renumbered. `parts` maps a name to its (board, schematic) reference, and
    its letters are the value. `nets` lists (label or None, [(name, pin), ...]). KiCad names a net without a label after
    a pin. The parts in `lost` have no link, those in `new` are not on the board yet and those in `dropped` no longer in
    the schematic. `edited` are the nets of the schematic if they differ, and `revalued` got another value there."""
    ids = {name: uid(0x500 + i) for i, name in enumerate(parts)}
    paths = {name: f"/{uid(0xA00 + i)}" for i, name in enumerate(parts)}
    values = {name: name.rstrip("0123456789") for name in parts}
    pads, index = defaultdict(list), {name: i for i, name in enumerate(parts)}

    def named(nets, side):
        for label, pins in nets:
            ref, pin = min((parts[name][side], pin) for name, pin in pins)
            yield label or f"{'Net' if len(pins) > 1 else 'unconnected'}-({ref}-Pad{pin})", pins
    for net, pins in named(nets, 0):
        for name, pin in pins:
            pads[name].append({"id": uid(0x1000 + len(ids) * int(pin) + index[name]), "number": pin, "net": net,
                               "geometry": "g", "clearance": None})
    netlist = [{"name": net, "nodes": [{"ref": parts[name][1], "pin": pin} for name, pin in pins if name not in dropped]}
               for net, pins in named(edited or nets, 1)]
    drawn, placed = [n for n in parts if n not in dropped], [n for n in parts if n not in new]
    components = [_synth_comp(parts[n][1], value=values[n] + "+" * (n in revalued), kiid_paths=[paths[n]])
                  for n in drawn]
    for name, comp in zip(drawn, components):
        comp["unit_pins"] = [p["number"] for p in pads[name]]
    return pcb_relink.match(
        {"components": components, "nets": netlist}, {parts[n][1]: [("1", paths[n])] for n in drawn},
        _synth_geometry([_synth_fp_geom(ids[n], parts[n][0]) for n in placed],
                        [_synth_pad(p["id"], ids[n], p["number"], p["net"], 0, 0) for n in placed for p in pads[n]]),
        {"footprints": [_synth_fp_meta(ids[n], parts[n][0], value=values[n], pads=pads[n],
                                       path="" if n in lost else paths[n]) for n in placed]})


def cells(count: int, labels=("COL{}", "GND")) -> list:
    """Matrix cells: sw1.2 - d1.1 on a net without a label, sw1.1 and d1.2 on labels."""
    return [net for i in range(1, count + 1) for net in (
        (labels[0].format(i), [(f"sw{i}", "1")]), (None, [(f"sw{i}", "2"), (f"d{i}", "1")]))] + [
        (labels[1], [(f"d{i}", "2") for i in range(1, count + 1)])]


def equal_instances(candidates: list) -> dict:
    return {c["ref"]: c["evidence"]["only_reference_decides_between"] for c in candidates}


class RenumberedPartsTest(unittest.TestCase):
    """KiCad names a net without a label after a pin, so the name follows the reference to another part."""

    SWAPPED = {"sw1": ("SW1", "SW1"), "d1": ("D1", "D2"), "sw2": ("SW2", "SW2"), "d2": ("D2", "D1")}
    PLAIN = {"sw1": ("SW1", "SW1"), "d1": ("D1", "D1"), "sw2": ("SW2", "SW2"), "d2": ("D2", "D2")}

    def kinds(self, rejected: list) -> dict:
        return {r["ref"]: [x["kind"] for x in r["reasons"]] for r in rejected}

    def test_linked_neighbours_contradict_swapped_equal_parts(self):
        candidates, rejected, linked = circuit(self.SWAPPED, cells(2), {"d1", "d2"})
        self.assertEqual((candidates, linked), ([], 2))
        self.assertEqual([(r["ref"], r["reasons"]) for r in rejected], [
            ("D1", [{"kind": "net_members_mismatch", "nets": [
                {"net": "Net-(D1-Pad1)", "only_on_board": ["SW1.2"], "only_in_schematic": ["SW2.2"]}]}]),
            ("D2", [{"kind": "net_members_mismatch", "nets": [
                {"net": "Net-(D2-Pad1)", "only_on_board": ["SW2.2"], "only_in_schematic": ["SW1.2"]}]}])])

    def test_the_same_parts_with_their_numbers_are_proved_by_the_neighbours(self):
        for lost in ({"d1", "d2"}, {"d1"}, set(self.PLAIN)):
            candidates, rejected, _ = circuit(self.PLAIN, cells(2), lost)
            self.assertEqual((equal_instances(candidates), rejected), ({self.PLAIN[n][0]: [] for n in lost}, []))

    def test_a_link_and_not_the_number_identifies_a_neighbour(self):
        # Both cells were renumbered as a whole: every name and number agrees, only the links of the switches do not.
        parts = {"sw1": ("SW1", "SW2"), "d1": ("D1", "D2"), "sw2": ("SW2", "SW1"), "d2": ("D2", "D1")}
        candidates, rejected, linked = circuit(parts, cells(2), {"d1", "d2"})
        self.assertEqual((candidates, self.kinds(rejected), linked),
                         ([], {"D1": ["net_members_mismatch"], "D2": ["net_members_mismatch"]}, 2))

    def test_a_chain_is_only_as_good_as_its_link_to_a_linked_part(self):
        # sw - d - r - c in each cell, and all but the switches changed places: r and c agree with each other.
        parts = {f"{part}{i}": (f"{part.upper()}{i}", f"{part.upper()}{i if part == 'sw' else 3 - i}")
                 for i in (1, 2) for part in ("sw", "d", "r", "c")}
        nets = [net for i in (1, 2) for net in (
            ("COL", [(f"sw{i}", "1")]), (None, [(f"sw{i}", "2"), (f"d{i}", "1")]),
            (None, [(f"d{i}", "2"), (f"r{i}", "1")]), (None, [(f"r{i}", "2"), (f"c{i}", "1")]),
            ("GND", [(f"c{i}", "2")]))]
        candidates, rejected, _ = circuit(parts, nets, {name for name in parts if name[0] != "s"})
        self.assertEqual(candidates, [])
        self.assertEqual(self.kinds(rejected), {
            ref + str(i): [kind] for i in (1, 2) for ref, kind in (
                ("D", "net_members_mismatch"), ("R", "neighbour_rejected"), ("C", "neighbour_rejected"))})
        reasons = {r["ref"]: r["reasons"] for r in rejected}
        self.assertEqual(reasons["R1"], [  # the cause, and not C1, which failed after it
            {"kind": "neighbour_rejected", "nets": [{"net": "Net-(D1-Pad2)", "pins": ["D1.2"]}]}])

    def test_a_neighbour_that_fails_for_another_reason_proves_nothing_either(self):
        parts = {"u1": ("U1", "U1"), "r1": ("R1", "R1"), "old": ("U2", "U2")}
        for linked, expected in ((False, {"R1": ["neighbour_rejected"], "U1": ["duplicate_board_reference"]}),
                                 (True, {"U1": ["duplicate_board_reference"]})):  # j1 confirms the net by itself
            with self.subTest(linked):
                nets = [(None, [("u1", "1"), ("r1", "1")] + [("j1", "1")] * linked), ("GND", [("r1", "2")])]
                extra = {"j1": ("J1", "J1"), "again": ("U1", "U3")}
                _, rejected, _ = circuit(parts | extra, nets, {"u1", "r1", "again"}, dropped={"again"})
                self.assertEqual(self.kinds(rejected), expected)

    def test_an_edit_elsewhere_in_the_schematic_rejects_no_other_part(self):
        parts = {name: (name.upper(), name.upper()) for name in ("a1", "d1", "j1", "sw1", "u1")}

        def nets(*on_automatic, col=("u1", "1"), other=("u1", "2")):
            """sw1.2 - d1.1 and `on_automatic` on a net named after a pin, sw1.1 and one pin of u1 on COL."""
            pins = [("sw1", "2"), ("d1", "1"), *on_automatic]
            return [(None, pins), ("COL", [("sw1", "1"), col]), ("X", [other]), ("GND", [("d1", "2")])] + [
                (None, [(name, "1")]) for name in ("a1", "j1") if (name, "1") not in pins]
        j1, a1 = [("j1", "1")], [("a1", "1")]
        for name, board, schematic, lost, expected in (
                ("pins of a linked part swapped on a labelled net", nets(), nets(col=("u1", "2"), other=("u1", "1")),
                 {"sw1"}, {"SW1"}),
                ("an unused pin joins", nets(), nets(*j1), {"d1"}, {"D1"}),
                ("a pin leaves", nets(*j1), nets(), {"d1"}, {"D1"}),
                ("an unused pin joins, no linked part", nets(), nets(*j1), {"d1", "sw1", "j1"}, {"D1", "SW1"}),
                ("a pin joins and gives the net another name", nets(), nets(*a1), {"d1"}, {"D1"}),
                ("a pin leaves and gives the net another name", nets(*a1), nets(), {"d1"}, {"D1"})):
            with self.subTest(name):
                candidates, _, _ = circuit(parts, board, lost, edited=schematic)
                self.assertEqual({c["ref"] for c in candidates}, expected)
        [candidate] = circuit(parts, nets(), {"d1"}, edited=nets(*a1))[0]
        [pad] = candidate["evidence"]["renamed_nets"]
        self.assertEqual((pad["number"], pad["board"], pad["schematic"]), ("1", "Net-(D1-Pad1)", "Net-(A1-Pad1)"))
        # Without a linked part nothing shows that it is the same net.
        candidates, rejected, _ = circuit(parts, nets(), {"d1", "sw1"}, edited=nets(*a1))
        self.assertEqual((candidates, self.kinds(rejected)),
                         ([], {"D1": ["pad_net_mismatch"], "SW1": ["pad_net_mismatch"]}))
        # The number of a linked neighbour in the name does not matter either.
        candidates, rejected, _ = circuit(parts | {"sw1": ("SW1", "B7")}, nets(), {"d1"})
        self.assertEqual(([c["ref"] for c in candidates], rejected), (["D1"], []))

    def test_an_edited_value_rejects_only_its_own_part(self):
        chain = {f"r{i}": (f"R{i}", f"R{i}") for i in range(1, 13)}
        nets = [("IN", [("r1", "1")]), *((None, [(f"r{i}", "2"), (f"r{i + 1}", "1")]) for i in range(1, 12)),
                ("OUT", [("r12", "2")])]
        candidates, rejected, _ = circuit(chain, nets, set(chain), revalued={"r9"})
        self.assertEqual((len(candidates), self.kinds(rejected)), (11, {"R9": ["value_mismatch"]}))
        self.assertEqual(set(map(len, equal_instances(candidates).values())), {0})

    def test_a_part_that_only_one_side_has_contradicts_nothing(self):
        nets = cells(2)
        nets[1][1].append(("r1", "1"))
        parts = self.PLAIN | {"r1": ("R1", "R1")}
        for sides in ({"new": {"r1"}}, {"dropped": {"r1"}}):
            for lost in ({"d1", "d2"}, {"d1", "sw1"}):
                with self.subTest(sides, lost=lost):
                    candidates, _, _ = circuit(parts, nets, lost | {"r1"}, **sides)
                    self.assertEqual({c["ref"] for c in candidates}, {parts[n][0] for n in lost})

    def test_equal_instances_are_named_where_only_the_reference_decides(self):
        rails = [("VCC", [(f"c{i}", "1") for i in (1, 2, 3)]), ("GND", [(f"c{i}", "2") for i in (1, 2, 3)])]
        caps = {f"c{i}": (f"C{i}", f"C{i}") for i in (1, 2, 3)}
        holes = {f"h{i}": (f"H{i}", f"H{i}") for i in (1, 2)}
        same = cells(2, ("COL", "GND"))
        for name, parts, nets, lost, expected in (
                ("caps", caps, rails, {"c1", "c2"}, {"C1": ["C1", "C2"], "C2": ["C1", "C2"]}),
                ("one cap", caps, rails, {"c1"}, {"C1": []}),
                ("holes without pins", holes, [], {"h1", "h2"}, {"H1": ["H1", "H2"], "H2": ["H1", "H2"]}),
                ("cells as a whole", self.PLAIN, same, set(self.PLAIN),
                 {"D1": ["D1", "D2"], "D2": ["D1", "D2"], "SW1": ["SW1", "SW2"], "SW2": ["SW1", "SW2"]}),
                ("cells with a linked switch", self.PLAIN, same, {"sw2", "d1", "d2"}, {"D1": [], "D2": [], "SW2": []})):
            with self.subTest(name):
                candidates, rejected, _ = circuit(parts, nets, lost)
                self.assertEqual((equal_instances(candidates), rejected), (expected, []))
        candidates, _, _ = circuit(caps, rails, {"c1"}, new={"c2"})  # the schematic may have had the other one first
        self.assertEqual(equal_instances(candidates), {"C1": ["C1", "C2"]})

    def test_a_second_footprint_that_fits_the_instance_is_named_too(self):
        # The schematic numbers the two capacitors the other way round and gives the new C2 another value or net.
        caps = {"c1": ("C1", "C2"), "c2": ("C2", "C1")}
        nets = [("VCC", [("c1", "1"), ("c2", "1")]), ("GND", [("c1", "2"), ("c2", "2")])]
        moved = [("VCC", [("c2", "1")]), ("VDD", [("c1", "1")]), nets[1]]
        for name, edit, kind in (("value", {"revalued": {"c1"}}, "value_mismatch"),
                                 ("net", {"edited": moved}, "pad_net_mismatch")):
            with self.subTest(name):
                candidates, rejected, _ = circuit(caps, nets, {"c1", "c2"}, **edit)
                self.assertEqual((equal_instances(candidates), self.kinds(rejected)),
                                 ({"C1": ["C1", "C2"]}, {"C2": [kind]}))

    def test_hundreds_of_equal_parts_take_no_minutes(self):
        """200 parts in a chain without links took two minutes, 400 equal capacitors one. Now about a second each."""
        chain = {f"d{i}": (f"D{i}", f"D{i}") for i in range(1, 201)}
        caps = {f"c{i}": (f"C{i}", f"C{i}") for i in range(1, 401)}
        for name, parts, nets, marked in (
                ("chain", chain, [("IN", [("d1", "1")]), ("OUT", [("d200", "2")]),
                                  *((None, [(f"d{i}", "2"), (f"d{i + 1}", "1")]) for i in range(1, 200))], 0),
                ("capacitors", caps, [("VCC", [(c, "1") for c in caps]), ("GND", [(c, "2") for c in caps])], 400)):
            with self.subTest(name):
                start = time.process_time()
                candidates, rejected, _ = circuit(parts, nets, set(parts))
                self.assertLess(time.process_time() - start, 20)
                self.assertEqual((len(candidates), rejected), (len(parts), []))
                self.assertEqual(sum(map(bool, equal_instances(candidates).values())), marked)

    def test_no_wrong_instance_of_a_random_board_is_offered_as_proved(self):
        """Renumbered boards as they are, with one part of another value and with one pin on another net. Such an edit can
        by chance make a wrong instance the only one that fits."""
        wrong, proved = [0, 0, 0], [0, 0, 0]
        for seed in range(1200):
            rng = random.Random(seed)
            kinds, count = rng.choices(("sw", "d", "r"), k=rng.randint(2, 4)), rng.randint(2, 4)
            names = [[f"{'abcd'[k]}{kind}{cell}" for k, kind in enumerate(kinds)] for cell in range(count)]
            free = {(name, pin): None for cell in names for name in cell for pin in "123"}
            joined = [(rng.randrange(len(kinds)), rng.choice("123"), rng.randrange(len(kinds)), rng.choice("123"))
                      for _ in range(rng.randint(1, 4))]
            nets = []
            for cell in names:
                for a, p, b, q in joined:
                    if (cell[a], p) != (cell[b], q) and (cell[a], p) in free and (cell[b], q) in free:
                        nets.append((None, [(cell[a], p), (cell[b], q)]))
                        del free[cell[a], p], free[cell[b], q]
            labels = defaultdict(list)
            for pin in free:
                labels[rng.choice(("GND", "GND", "GND", f"COL{pin[0][-1]}", None))].append(pin)
            nets += [(None, [pin]) for pin in labels.pop(None, ())] + list(labels.items())
            order = [cell[:] for cell in names]
            rng.shuffle(order)
            order = [name for cell in order for name in cell]
            if rng.random() < 0.5:
                rng.shuffle(order)
            parts = {name: [None, None] for cell in names for name in cell}
            for side, sequence in enumerate(([name for cell in names for name in cell], order)):
                used = defaultdict(int)
                for name in sequence:
                    prefix = name[1:].rstrip("0123456789").upper()
                    used[prefix] += 1
                    parts[name][side] = f"{prefix}{used[prefix]}"
            share, new = rng.choice((0.5, 0.8, 1.0)), {name for name in parts if rng.random() < 0.05}
            edited, revalued = [(label, pins[:]) for label, pins in nets], set()
            if seed % 3 == 1:
                revalued, new = {rng.choice(list(parts))}, set()
            elif seed % 3 == 2:
                pin, new = rng.choice(rng.choice(edited)[1]), set()
                for _, pins in edited:
                    if pin in pins:
                        pins.remove(pin)
                rng.choice(edited)[1].append(pin)
                edited = [net for net in edited if net[1]]
            candidates, _, _ = circuit(parts, nets, {name for name in parts if rng.random() < share}, new=new,
                                       edited=edited, revalued=revalued)
            truth = dict(parts.values())
            for c in candidates:
                if truth[c["ref"]] != c["ref"]:
                    named = c["evidence"]["only_reference_decides_between"]
                    wrong[seed % 3] += 1
                    proved[seed % 3] += not named
                    if not seed % 3:
                        self.assertIn(truth[c["ref"]], named, (seed, c["ref"]))
        self.assertGreater(min(wrong), 50)  # the boards do hold instances that nothing but the reference tells apart
        self.assertLessEqual(sum(proved), 1, (wrong, proved))


class EvidenceTest(unittest.TestCase):
    def test_a_complete_match_names_its_evidence_and_the_exact_change(self):
        candidates, rejected, linked = Case().match()
        self.assertEqual((rejected, linked), ([], 0))
        self.assertEqual(candidates, [{
            "ref": "U1", "id": FP, "locked": False,
            "evidence": {"value": "10k", "fpid": "TestLib:R_0402", "pins": 3, "pads": 6, "renamed_nets": [],
                         "procurement": {"mpn": "PART-1"}, "procurement_missing_on": {"lcsc": "board"},
                         "only_reference_decides_between": []},
            "before": {"path": "", "sheetname": "", "sheetfile": ""},
            "after": {"path": PATH, "sheetname": "/Sub/", "sheetfile": "sub.kicad_sch"}}])

    def test_every_missing_piece_of_evidence_rejects(self):
        def pad(index, **values):
            return lambda c: c.pads[index].update(values)

        def comp(**values):
            return lambda c: c.comp.update(values)

        def fp(**values):
            return lambda c: c.fp.update(values)

        def twin(path, **values):  # a second footprint
            return lambda c: c.meta["footprints"].append(_synth_fp_meta(OTHER, values.pop("ref", "U1"), path=path))

        def second(ref, **values):  # a second schematic component
            return lambda c: c.nl["components"].append(_synth_comp(ref, **values))

        def field(name, text):
            return lambda c: c.fp["fields"].update({name: {"id": uid(0x902), "text": text, "visible": False}})

        cases = {
            "present but different path": (fp(path=f"/{uid(0xBAD)}"), "incompatible_link"),
            "board-only part": (fp(board_only=True), "board_only"),
            "two footprints with the reference": (twin(""), "duplicate_board_reference"),
            "one of them linked": (twin(PATH), "duplicate_board_reference"),
            "instance taken by a renamed footprint": (twin(UNIT_B, ref="U9"), "instance_already_linked"),
            "instance taken through a unit on another sheet": (  # KiCad's netlist names the units of one sheet only
                lambda c: (c.comp.update(kiid_paths=[PATH]), twin(UNIT_B, ref="U9")(c)), "instance_already_linked"),
            "reference not in the schematic": (fp(ref="U2"), "no_schematic_component"),
            "two components with the reference": (second("U1", kiid_paths=[f"/{uid(0xA09)}"]),
                                                  "ambiguous_schematic_reference"),
            "repeated sheet hidden by the netlist": (
                lambda c: c.instances["U1"].append(("2", f"/{uid(0x5E)}/{uid(0xA02)}")), "ambiguous_schematic_reference"),
            "path shared by another component": (second("U3", kiid_paths=[UNIT_B]), "ambiguous_instance_path"),
            "no instance path": (comp(kiid_path="", kiid_paths=[]), "missing_instance_path"),
            "path unknown to the sheets": (lambda c: c.instances.update(U1=[("1", PATH)]), "missing_instance_path"),
            "excluded from board": (comp(exclude_from_board=True), "excluded_from_board"),
            "value": (comp(value="22k"), "value_mismatch"),
            "footprint": (comp(footprint="TestLib:Quad4"), "fpid_mismatch"),
            "no footprint assigned on either side": (
                lambda c: (c.comp.update(footprint=""), c.fp.update(fpid="")), "fpid_mismatch"),
            "pad without a pin": (pad(1, number="MP"), "pin_set_mismatch"),
            "pin without a pad": (comp(unit_pins=["1", "2", "3", "4"]), "pin_set_mismatch"),
            "pin only on a paste pad": (lambda c: c.non_copper.add(c.pads[0]["id"]), "pin_set_mismatch"),
            "first of two pads of a pin": (pad(1, net="A"), "pad_net_mismatch"),
            "last of two pads of a pin": (pad(2, net="A"), "pad_net_mismatch"),
            "unconnected pad without its name": (pad(3, net=""), "pad_net_mismatch"),
            "unconnected name of another pin": (pad(4, net="unconnected-(U1-NC-Pad4)"), "pad_net_mismatch"),
            "text after the unconnected name": (pad(4, net=NC + "_1x"), "pad_net_mismatch"),
            "suffix on an ordinary net": (pad(0, net="A_1"), "pad_net_mismatch"),
            "net on a pad without a number": (pad(5, net="GND"), "pad_net_mismatch"),
            "pin on two nets": (lambda c: c.nl["nets"][0]["nodes"].append({"ref": "U1", "pin": "2"}),
                                "ambiguous_pin_net"),
            "part number": (field("MPN", "PART-2"), "procurement_conflict"),
            "supplier number": (field("Vendor", "LCSC C999"), "procurement_conflict"),
            "manufacturer": (lambda c: (field("Manufacturer", "Other")(c), c.comp["fields"].update(manufacturer="Maker")),
                             "procurement_conflict"),
            "another sheet instance": (fp(sheetname="/Sub2/", sheetfile="sub.kicad_sch"), "sheet_conflict"),
            "same sheet below another one": (fp(sheetname="/Top/Sub/", sheetfile="sub.kicad_sch"), "sheet_conflict"),
            "another sheet file": (fp(sheetfile="old.kicad_sch"), "sheet_conflict"),
        }
        for name, (change, kind) in cases.items():
            with self.subTest(name):
                case = Case()
                change(case)
                candidates, rejected, _linked = case.match()
                self.assertEqual(candidates, [])
                reasons = {r["id"]: [x["kind"] for x in r["reasons"]] for r in rejected}
                self.assertEqual(reasons[FP], [kind], rejected)

    def test_reasons_name_the_exact_items(self):
        case = Case()
        case.pads[2]["net"] = "A"
        case.comp["value"] = "22k"
        case.fp["fields"]["MPN"]["text"] = "PART-2"
        _, [entry], _ = case.match()
        self.assertEqual(entry, {"ref": "U1", "id": FP, "blocks_sync": True, "may_be": [], "reasons": [
            {"kind": "value_mismatch", "board": "10k", "schematic": "22k"},
            {"kind": "pad_net_mismatch",
             "pads": [{"id": case.pads[2]["id"], "number": "2", "board": "A", "schematic": "GND"}]},
            {"kind": "procurement_conflict", "fields": {"mpn": {"board": "PART-2", "schematic": "PART-1"}}}]})

    def test_remaining_sheet_names_of_older_boards_agree(self):
        for board, schematic in (("Sub", "/Sub/"), ("/Sub/", "/Sub/"), ("Leaf", "/Top/Leaf/"),
                                 ("/Top/Leaf/", "/Top/Leaf/"), ("Root", "/"), ("/", "/")):
            with self.subTest(board):
                case = Case()
                case.fp["sheetname"], case.comp["sheetname"] = board, schematic
                self.assertEqual(case.match()[1], [])

    def test_a_linked_footprint_is_neither_candidate_nor_rejected(self):
        for path in (PATH, UNIT_B.upper()):
            case = Case()
            case.fp["path"] = path
            self.assertEqual(case.match(), ([], [], 1))
            case.fp["ref"] = "U7"  # renumbered in the schematic since: the link is right, and sync names the reference
            self.assertEqual(case.match(), ([], [], 1))

    def test_paste_pads_may_lack_the_net_of_their_number(self):
        case = Case()
        case.pads[2]["net"] = ""
        case.non_copper = {case.pads[2]["id"]}
        self.assertEqual(len(case.match()[0]), 1)


def _sheet(sheet_id: str, name: str, x: int) -> str:
    return (f'(sheet (at {x} 20) (size 20 15) (uuid "{sheet_id}") '
            f'(property "Sheetname" "{name}" (at {x} 19 0) {FONT}) '
            f'(property "Sheetfile" "ch.kicad_sch" (at {x} 36 0) {FONT}))')


ROOT, CH_A, CH_B = uid(0xB001), uid(0xB00A), uid(0xB00B)
SYM_R, SYM_U1A, SYM_U1B, SYM_J1 = uid(0xB101), uid(0xB102), uid(0xB103), uid(0xB104)


def _channel(refs=("R101", "R201"), dual=()) -> str:
    """The sheet used by ChA and ChB: one resistor, and optionally a two-unit part with one reference per instance."""
    def rows(names, unit):
        return [(f"/{ROOT}/{sheet}", name, unit) for sheet, name in zip((CH_A, CH_B), names)]
    body = [_sch_symbol("Local:R", refs[0], "10k", "TestLib:R_0402", SYM_R, 50, 50, pin_seed=0xB200,
                        extra_fields={"MPN": "PART-1", "LCSC": "C100"}, instances=rows(refs, 1)),
            _sch_label("SIG", 50, 47.46, uid(0xB210), global_label=False), _sch_label("GND", 50, 52.54, uid(0xB211))]
    for unit, symbol, pins, x in ((1, uid(0xB105), ("1", "2"), 80), (2, uid(0xB106), ("3", "4"), 110)) if dual else ():
        body += [_sch_symbol("Local:Dual", dual[0], "Dual", "TestLib:Quad4", symbol, x, 50, unit=unit, pins=pins,
                             pin_seed=0xB220 + 16 * unit, instances=rows(dual, unit)),
                 _sch_label("A", x, 47.46, uid(0xB250 + unit)), _sch_label("GND", x, 52.54, uid(0xB260 + unit))]
    return _sch_doc(uid(0xB002), [_lib_sym_r(), _lib_sym_dual()], body)


class SymbolInstancesTest(unittest.TestCase):
    def test_each_sheet_instance_of_a_symbol_is_listed_with_its_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "p.kicad_sch").write_text(
                _sch_doc(ROOT, [], [_sheet(CH_A, "ChA", 20), _sheet(CH_B, "ChB", 50)]), encoding="utf-8")
            (root / "ch.kicad_sch").write_text(_channel(dual=("U1", "U1")), encoding="utf-8")
            found = pcb_relink.symbol_instances(root / "p.kicad_sch")
        self.assertEqual(found, {
            "R101": [("1", f"/{CH_A}/{SYM_R}")], "R201": [("1", f"/{CH_B}/{SYM_R}")],
            "U1": [("1", f"/{CH_A}/{uid(0xB105)}"), ("2", f"/{CH_A}/{uid(0xB106)}"),
                   ("1", f"/{CH_B}/{uid(0xB105)}"), ("2", f"/{CH_B}/{uid(0xB106)}")]})

    # Instance blocks of several projects as a copied or merged sheet holds them, and the reference KiCad 10 shows.
    SHARED = {"own block last": ((("old", ROOT, "R11"), ("p", ROOT, "R12")), "R12"),
              "own block first": ((("p", ROOT, "R21"), ("old", ROOT, "R22")), "R22"),
              "no instance here": ((("old", CH_A, "R31"), ("other", CH_B, "R32")), "R31"),
              "one of them twice": ((("old", CH_A, "R41"), ("other", CH_B, "R42"), ("new", CH_A, "R43")), "R42")}

    def shared_sheet(self, folder: Path) -> Path:
        body = []
        for i, (rows, _) in enumerate(self.SHARED.values()):
            symbol = _sch_symbol("Local:R", "R99", "10k", "TestLib:R_0402", uid(0xB500 + i), 50.8, 50.8 + 12.7 * i,
                                 pin_seed=0xB510 + 2 * i)
            blocks = " ".join(f'(project "{name}" (path "/{path}" (reference "{ref}") (unit 1)))'
                              for name, path, ref in rows)
            body.append(symbol[:symbol.index("(instances")] + f"(instances {blocks}))")
        sch = folder / "p.kicad_sch"
        sch.write_text(_sch_doc(ROOT, [_lib_sym_r()], body), encoding="utf-8")
        return sch

    def test_the_instance_kicad_uses_when_a_symbol_holds_those_of_several_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            sch = self.shared_sheet(Path(tmp))
            expected = {ref: [f"/{uid(0xB500 + i)}"] for i, (_, ref) in enumerate(self.SHARED.values())}
            found = pcb_relink.symbol_instances(sch)
            self.assertEqual({ref: [path for _, path in rows] for ref, rows in found.items()}, expected)
            if KICAD:
                nl = pcb_sync._export_fresh_netlist(sch, Path(tmp), 120.0)
                self.assertEqual({c["ref"]: c["kiid_paths"] for c in nl["components"]}, expected)


class LinkOperationTest(unittest.TestCase):
    OP = {"op": "footprint_link", "id": FP, "path": f"/{uid(0x5E)}/{uid(0xA01)}", "sheetname": "/Sub/",
          "sheetfile": "sub.kicad_sch"}

    def delta(self, *ops):
        geometry = _synth_geometry([_synth_fp_geom(FP, "U1"), _synth_fp_geom(OTHER, "U2")])
        return validate_delta({"schema": "kai.pcb-delta/1", "input_hashes": geometry["provenance"]["input_hashes"],
                               "new_nets": [], "operations": list(ops)}, geometry)

    def test_a_link_needs_a_uuid_path_and_owns_the_sheet_fields(self):
        self.delta(self.OP, {**self.OP, "id": OTHER, "path": PATH})
        for path in ("", "/", "relative", "//", f"{PATH}/", "/R1"):
            with self.subTest(path), self.assertRaisesRegex(ContractError, "/operations/0/path"):
                self.delta({**self.OP, "path": path})
        with self.assertRaisesRegex(ContractError, "conflicting operations"):
            self.delta(self.OP, {"op": "footprint_meta", "id": FP, "sheetname": "", "sheetfile": ""})
        with self.assertRaisesRegex(ContractError, "duplicate"):
            self.delta(self.OP, {**self.OP, "id": OTHER, "path": self.OP["path"].upper()})

    def test_only_the_requested_link_may_change_and_only_from_empty(self):
        def meta(**values):
            return {"footprints": [{**copy.deepcopy(_synth_fp_meta(FP, "U1")), "sheetname": "", "sheetfile": "",
                                    "locked": True, **values}]}
        linked = {k: self.OP[k] for k in ("path", "sheetname", "sheetfile")}
        delta = {"operations": [self.OP]}
        changes, locked = verify_sync_meta(meta(), meta(**linked), delta, [None])
        self.assertEqual((changes, locked), ([{"id": FP, "ref": "U1", "ops": ["footprint_link"], "locked": True}], [FP]))
        for name, before, after, ops in (
                ("not written", {}, {}, delta), ("other path", {}, {**linked, "path": PATH}, delta),
                ("overwritten", {"path": PATH}, linked, delta), ("not requested", {}, linked, {"operations": []}),
                ("sheet not written", {}, {**linked, "sheetfile": ""}, delta),
                ("value changed too", {}, {**linked, "value": "1k"}, delta),
                ("flag changed too", {}, {**linked, "dnp": True}, delta)):
            with self.subTest(name), self.assertRaises(BuildError):
                verify_sync_meta(meta(**before), meta(**after), ops, [None])

    def test_a_field_without_a_stored_uuid_is_compared_by_its_content(self):
        """KiCad gives a field the file has no UUID for a new one on every load."""
        def meta(n, text=""):
            return {"footprints": [{**copy.deepcopy(_synth_fp_meta(FP, "H1")), "fields": {
                "Datasheet": {"id": uid(n), "text": text, "visible": False}}}]}
        nothing = {"operations": []}
        self.assertEqual(verify_sync_meta(meta(1), meta(2), nothing, [], stored_ids={uid(3)}), ([], []))
        for before, after, stored in ((meta(1), meta(2), {uid(1)}), (meta(1), meta(2, "new"), set()),
                                      (meta(1), meta(2), None)):
            with self.subTest(stored=stored), self.assertRaisesRegex(BuildError, r"\['Datasheet'\] of H1"):
                verify_sync_meta(before, after, nothing, [], stored_ids=stored)


# Beside kboard's nets: what the schematics of LiveTest give these pads, from 20 on those of the renumbered one.
EXTRA_NETS = {"/ChA/SIG": 10, "/ChB/SIG": 11, "unconnected-(U1B-B2-Pad4)": 12, "unconnected-(J1-Pad1)": 13,
              "unconnected-(J1-Pad1)_1": 14, "Net-(D1-Pad1)": 20, "Net-(D2-Pad1)": 21, "Net-(D3-Pad1)": 22,
              "Net-(D4-Pad1)": 23, "unconnected-(A1-Pad1)": 24, "unconnected-(J2-Pad1)": 25, "A": 1, "B": 2, "GND": 3}


def _pads(base: int, *rows) -> str:
    return "".join(f'(pad "{number}" smd roundrect (at {x} {y}) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
                   f'(roundrect_rratio 0.25) (net {EXTRA_NETS[net]} "{net}") (uuid "{uid(base + i)}"))'
                   for i, (number, x, y, net) in enumerate(rows))


def _files() -> dict[str, str]:
    root = _sch_doc(ROOT, [_lib_sym_r(), _lib_sym_dual()], [
        _sheet(CH_A, "ChA", 20), _sheet(CH_B, "ChB", 50),
        _sch_symbol("Local:Dual", "U1", "Dual", "TestLib:Quad4", SYM_U1A, 60, 80, pin_seed=0xB300, root_uuid=ROOT),
        _sch_label("A", 60, 77.46, uid(0xB310)), _sch_label("B", 60, 82.54, uid(0xB311)),
        _sch_symbol("Local:Dual", "U1", "Dual", "TestLib:Quad4", SYM_U1B, 90, 80, unit=2, pins=("3", "4"),
                    pin_seed=0xB320, root_uuid=ROOT),
        _sch_label("GND", 90, 77.46, uid(0xB330)), f'(no_connect (at 90 82.54) (uuid "{uid(0xB331)}"))',
        _sch_symbol("Local:R", "J1", "Conn", "TestLib:DupPad", SYM_J1, 120, 80, pin_seed=0xB340, root_uuid=ROOT),
        f'(no_connect (at 120 77.46) (uuid "{uid(0xB350)}"))', _sch_label("GND", 120, 82.54, uid(0xB351))])
    r0402 = (("1", -0.5, 0), ("2", 0.5, 0))
    mpn = f'(property "MPN" "PART-1" (at 0 2.5 0) (layer "F.Fab") (uuid "{uid(0xB400)}") {FONT})'
    local = (f'(fp_line (start -1 0.8) (end 1 0.8) (stroke (width 0.12) (type solid)) (layer "F.SilkS") '
             f'(uuid "{uid(0xB401)}"))')
    items = [f'(net {n} "{name}")' for name, n in EXTRA_NETS.items() if 10 <= n < 20] + [
        _board_fp(1, "R101", "10k", "TestLib:R_0402", 10, 10, extra_props=mpn, extra_body="(locked yes) " + local,
                  pads_sexpr=_pads(0xB410, *((*p, n) for p, n in zip(r0402, ("/ChA/SIG", "GND"))))),
        _board_fp(2, "R201", "10k", "TestLib:R_0402", 20, 10,
                  pads_sexpr=_pads(0xB420, *((*p, n) for p, n in zip(r0402, ("/ChB/SIG", "GND"))))),
        _board_fp(3, "U1", "Dual", "TestLib:Quad4", 10, 20, pads_sexpr=_pads(
            0xB430, ("1", -1, -0.6, "A"), ("2", -1, 0.6, "B"), ("3", 1, -0.6, "GND"),
            ("4", 1, 0.6, "unconnected-(U1B-B2-Pad4)"))),
        _board_fp(4, "J1", "Conn", "TestLib:DupPad", 20, 20, pads_sexpr=_pads(
            0xB440, ("1", -1, -0.6, "unconnected-(J1-Pad1)"), ("1", -1, 0.6, "unconnected-(J1-Pad1)_1"),
            ("2", 1, 0, "GND"))),
        kseg(0xB450, "A", 9, 19.4, 5, 19.4)]
    return {"p.kicad_pcb": kboard(*items, cutout=False), "p.kicad_pro": PRO_TEXT, "p.kicad_sch": root,
            "ch.kicad_sch": _channel(), **lib_files()}


LINKS = {"R101": (f"/{CH_A}/{SYM_R}", "/ChA/", "ch.kicad_sch"), "R201": (f"/{CH_B}/{SYM_R}", "/ChB/", "ch.kicad_sch"),
         "J1": (f"/{SYM_J1}", "/", "p.kicad_sch")}  # U1: the unit KiCad lists first


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.run_ = make_project_run(self, {"p.kicad_pcb": "(kicad_pcb)", "p.kicad_pro": PRO_TEXT,
                                            "p.kicad_sch": "(kicad_sch)"})

    def plan(self, **values):
        case = Case()
        for key, value in values.items():
            setattr(case, key, value)
        candidates, rejected, linked = case.match()
        sch = self.run_.project_files("work")["sch"]
        return pcb_relink.make_plan("work", sch, self.run_.tree("work"), {"proj/p.kicad_sch": core.sha256_file(sch)},
                                    {"board": "a" * 64, "project": "b" * 64, "rules": None}, candidates, rejected,
                                    linked, allow_missing_outline=False)

    def test_the_digest_binds_inputs_evidence_and_change(self):
        base = self.plan()
        self.assertEqual(base.digest, self.plan().digest)
        self.assertEqual(base.delta["operations"], [{"op": "footprint_link", "id": FP, "path": PATH,
                                                     "sheetname": "/Sub/", "sheetfile": "sub.kicad_sch"}])
        candidates, rejected = base.candidates, base.rejected
        args = {"selector": "work", "schematic": base.schematic, "tree_root": base.tree_root,
                "schematic_hashes": base.schematic_hashes, "hashes": base.delta["input_hashes"],
                "candidates": candidates, "rejected": rejected, "linked": 0}
        for change in ({"selector": "edit:x"}, {"schematic_hashes": {"proj/p.kicad_sch": "c" * 64}},
                       {"hashes": {"board": "d" * 64, "project": "b" * 64, "rules": None}},
                       {"hashes": {"board": "a" * 64, "project": None, "rules": None}},
                       {"candidates": [{**candidates[0], "locked": True}]},
                       {"rejected": [{"ref": "X", "id": OTHER, "reasons": []}]}):
            with self.subTest(change):
                other = pcb_relink.make_plan(**{**args, **change}, allow_missing_outline=False)
                self.assertNotEqual(other.digest, base.digest)
        self.assertIsNone(pcb_relink.make_plan(**{**args, "candidates": []}, allow_missing_outline=False).digest)

    def test_preview_never_builds_and_another_digest_is_refused(self):
        plan = self.plan()
        with mock.patch.object(pcb_relink, "plan_relink", return_value=plan), \
                mock.patch.object(pcb_build, "build", return_value="built") as build:
            self.assertEqual(pcb_relink.relink(self.run_, "fix"), (plan, None))
            for digest in ("0" * 64, plan.digest[:12], ""):
                with self.assertRaisesRegex(ContractError, "/apply.*preview"):
                    pcb_relink.relink(self.run_, "fix", apply=digest)
            build.assert_not_called()
            self.assertEqual(pcb_relink.relink(self.run_, "fix", apply=plan.digest), (plan, "built"))
        self.assertEqual(build.call_args.args, (self.run_, "fix", plan.delta))
        guard = build.call_args.kwargs["pre_publish_check"]
        guard()
        plan.schematic.write_text("(kicad_sch changed)", encoding="utf-8")
        with self.assertRaisesRegex(BuildError, "/schematic"):
            guard()

    def test_an_existing_copy_is_refused_before_there_is_a_plan_to_review(self):
        (self.run_.path / "scratch" / "edit" / "fix").mkdir(parents=True)
        with mock.patch.object(pcb_relink, "plan_relink", return_value=self.plan()) as planned:
            for extra in ([], ["--apply", "0" * 64]):
                rc, out, err = run_cli(["pcb", "relink", str(self.run_.path), "fix", *extra])
                self.assertEqual((rc, out), (2, ""))
                self.assertIn("edit copy already exists", err)
            planned.assert_not_called()
            pcb_relink.relink(self.run_, "fix", continue_edit=True)
            planned.assert_called_once()

    def test_a_second_top_level_sheet_is_refused(self):
        pro = self.run_.project_files("work")["pro"]
        for names, refused in ((["p.kicad_sch"], False), (["p.kicad_sch", "q.kicad_sch"], True)):
            data = json.loads(PRO_TEXT)
            data["schematic"] = {"top_level_sheets": [{"filename": name, "name": name, "uuid": ROOT} for name in names]}
            pro.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(names), mock.patch.object(pcb_sync, "_export_fresh_netlist", side_effect=OSError("read")):
                with self.assertRaisesRegex(pcb_io.PCBIOError, r"p\.kicad_sch, q\.kicad_sch" if refused else "read"):
                    pcb_relink.plan_relink(self.run_, "fix")

    def test_the_last_line_says_what_is_left_to_decide(self):
        def rejected(ref, kind, blocks, may_be=()):
            return {"ref": ref, "id": OTHER, "blocks_sync": blocks, "may_be": list(may_be), "reasons": [{"kind": kind}]}

        def line(candidates, entries, continue_edit=False):
            plan = self.plan()
            changed = pcb_relink.make_plan(
                "work", plan.schematic, plan.tree_root, {}, {}, candidates, entries, 3, allow_missing_outline=False)
            return changed, pcb_relink.preview_line(changed, self.run_, "fix", continue_edit)
        hole, value = rejected("H1", "no_schematic_component", False), rejected("J1", "value_mismatch", True)
        again = f"kai pcb relink {self.run_.path.name} fix"
        prepare = f"Correct what is wrong on an edit copy (kai edit {self.run_.path.name} fix --prepare), then "
        self.assertEqual(line([], [])[1], "preview only, nothing to repair")
        self.assertEqual(line([], [hole])[1],
                         "preview only, nothing to repair: sync leaves the 1 rejected footprint(s) alone")
        followers = [rejected(f"R{i}", "neighbour_rejected", True) for i in range(1, 12)]
        self.assertEqual(line([], [*followers, hole, value])[1],
                         "preview only: no footprint qualifies. Still blocking sync: J1 (value_mismatch); 11 more depend "
                         f"on rejected neighbours. {prepare}preview again with {again} --continue")
        self.assertIn("Still blocking sync: R1 (neighbour_rejected). Correct what is wrong on the edit copy, then",
                      line([], followers[:1], continue_edit=True)[1])
        renumbered = [rejected("D2", "no_schematic_component", False, ["D9"]),
                      rejected("C2", "instance_already_linked", False, ["C1", "C5", "C6", "C7"]),
                      rejected("C3", "duplicate_board_reference", False)]
        self.assertEqual(line([], renumbered)[1],
                         "preview only: no footprint qualifies. Sync leaves these as they are and may add their parts a "
                         "second time: D2 (no_schematic_component; may be D9), C2 (instance_already_linked; may be C1, "
                         f"C5, C6 and 1 more), C3 (duplicate_board_reference). {prepare}preview again with {again} "
                         "--continue")
        self.assertIn("D2 (incompatible_link; may be D9, then its old link must go too).",
                      line([], [rejected("D2", "incompatible_link", False, ["D9"])])[1])
        [candidate] = self.plan().candidates
        plan, text = line([candidate], [hole])
        self.assertEqual(text, "preview only: review every candidate. Repair exactly this plan with "
                               f"{again} --apply {plan.digest}")
        guess = {**candidate, "evidence": {**candidate["evidence"], "only_reference_decides_between": ["U1", "U2"]}}
        plan, text = line([guess] * 12, [value, renumbered[0]], continue_edit=True)
        self.assertEqual(text, "preview only: review every candidate. Only the reference decides between equal parts "
                               f"for {', '.join(['U1'] * 10)} and 2 more. Still blocking sync: J1 (value_mismatch). Sync "
                               "leaves these as they are and may add their parts a second time: D2 "
                               "(no_schematic_component; may be D9). Repair exactly this plan with "
                               f"{again} --continue --apply {plan.digest}")

    def test_the_preview_is_an_edit_result_without_a_checked_copy(self):
        plan = self.plan()
        with mock.patch.object(pcb_relink, "plan_relink", return_value=plan):
            rc, out, err = run_cli(["--json", "pcb", "relink", str(self.run_.path), "fix", "--continue"])
        got = json.loads(out)
        self.assertEqual((rc, got["command"], got["coverage"], got["adoption"]["status"], got["reports"]),
                         (0, ["pcb", "relink"], "skipped", "not_evaluated", []), err)
        self.assertEqual((got["data"]["changed"], got["data"]["candidates"]), (False, plan.candidates))
        self.assertIn(f"kai pcb relink {self.run_.path.name} fix --continue --apply {plan.digest}", got["messages"][-1])


class SyncHintTest(unittest.TestCase):
    def test_rejected_footprints_that_stop_sync_are_marked(self):
        case = Case()
        case.comp["value"] = "22k"
        r1, r2 = f"/{uid(0xA11)}", f"/{uid(0xA12)}"
        case.nl["components"] += [_synth_comp("R1", kiid_paths=[r1]), _synth_comp("R2", kiid_paths=[r2]),
                                  _synth_comp("R3", kiid_paths=[f"/{uid(0xA13)}"], exclude_from_board=True)]
        case.meta["footprints"] += [
            _synth_fp_meta(uid(0x110 + i), ref, path=path, board_only=only) for i, (ref, path, only) in enumerate((
                ("R1", r1, False), ("R1", "", False),  # a linked footprint and another one with its reference
                ("R2", f"/{uid(0xBAD)}", False), ("R3", "", False), ("H1", "", False), ("LOGO", "", True)))]
        _, rejected, _ = case.match()
        self.assertEqual({r["ref"]: r["blocks_sync"] for r in rejected},
                         {"U1": True, "R1": False, "R2": True, "R3": False, "H1": False, "LOGO": False})
        geometry = _synth_geometry([_synth_fp_geom(f["id"], f["ref"]) for f in case.meta["footprints"]])
        plan = pcb_sync._compute_plan(
            selector="work", proj_dir=Path("."), pro_path=None, sch=Path("p.kicad_sch"), pcb=Path("p.kicad_pcb"),
            hashes=geometry["provenance"]["input_hashes"], nl=case.nl, geometry=geometry, sync_meta=case.meta,
            net_tie_groups={}, routed_pads={}, resolver=object())
        self.assertEqual({b["ref"] for b in plan.blockers if b["kind"] == "reference_collision"}, {"U1", "R2"})

    def test_a_footprint_that_may_be_a_new_part_is_not_called_extra(self):
        """What sync would add although the footprint for it may already be on the board under an old reference."""
        case = Case()
        paths = {ref: f"/{uid(0xA20 + i)}" for i, ref in enumerate(("R1", "R2", "D9", "D8", "C5", "X1"))}
        for ref, value, fpid in (("R1", "1k", "L:R"), ("R2", "1k", "L:R"), ("D9", "LED", "L:D"), ("D8", "TVS", "L:D"),
                                 ("C5", "2u2", "L:C"), ("X1", "Logo", "L:X")):
            case.nl["components"].append(_synth_comp(ref, value=value, footprint=fpid, kiid_paths=[paths[ref]]))
            case.instances[ref] = [("1", paths[ref])]
        for i, (ref, value, fpid, path) in enumerate((
                ("R1", "1k", "L:R", paths["R2"]), ("R2", "1k", "L:R", ""),  # they changed numbers, and one kept its link
                ("D2", "LED", "L:D", ""), ("D3", "BAT", "Old:D", ""), ("C2", "1u", "L:C", ""), ("H1", "Hole", "L:H", ""),
                ("H1", "Hole", "L:H", ""), ("LOGO", "Logo", "L:X", ""))):
            case.meta["footprints"].append(_synth_fp_meta(uid(0x110 + i), ref, value=value, fpid=fpid, path=path,
                                                          board_only=ref == "LOGO"))
        candidates, rejected, _ = case.match()
        self.assertEqual([c["ref"] for c in candidates], ["U1"])
        self.assertEqual([(r["ref"], r["reasons"][0]["kind"], r["blocks_sync"], r["may_be"]) for r in rejected], [
            ("C2", "no_schematic_component", False, ["C5"]),  # of another value, but none has its value
            ("D2", "no_schematic_component", False, ["D9"]), ("D3", "no_schematic_component", False, ["D8", "D9"]),
            ("H1", "no_schematic_component", False, []), ("H1", "no_schematic_component", False, []),
            ("LOGO", "board_only", False, []), ("R2", "instance_already_linked", False, ["R1"])])

    def test_the_collision_names_relink_only_without_a_path(self):
        for path, named in (("", True), ("/", True), (f"/{uid(0xBAD)}", False)):
            with self.subTest(path):
                case = Case()
                case.fp["path"] = path
                geometry = _synth_geometry([_synth_fp_geom(FP, "U1")])
                plan = pcb_sync._compute_plan(
                    selector="work", proj_dir=Path("."), pro_path=None, sch=Path("p.kicad_sch"), pcb=Path("p.kicad_pcb"),
                    hashes=geometry["provenance"]["input_hashes"], nl=case.nl, geometry=geometry, sync_meta=case.meta,
                    net_tie_groups={}, routed_pads={}, resolver=object())
                [blocker] = [b for b in plan.blockers if b["kind"] == "reference_collision"]
                self.assertEqual("kai pcb relink" in blocker["reason"], named, blocker)
                self.assertEqual("different KIID_PATH" in blocker["reason"], not named, blocker)


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class LiveTest(unittest.TestCase):
    def cli(self, code, *argv):
        rc, out, err = run_cli(["pcb", *argv])
        self.assertEqual(rc, code, err or out)
        return leading_json(out) if code == 0 or not err else err

    def forms(self, board: Path) -> dict:
        """The saved board as nested lists by item, with the link of every footprint taken out."""
        root, _ = library.parse_sexpr(board.read_text(encoding="utf-8"))
        return [[x for x in form if not (form[0] == "footprint" and x[0] in ("path", "sheetname", "sheetfile"))]
                if isinstance(form, list) else form for form in root]

    def resaved(self, board: Path) -> Path:
        """`board` loaded and saved by KiCad without an edit."""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(core.remove_tree, folder, folder.parent)
        script, out = folder / "noop.py", folder / "resaved.kicad_pcb"
        script.write_text("def edit(board, pcbnew, kai):\n    pass\n", encoding="utf-8")
        res = get_backend().run_script(board, script, out, timeout=120.0)
        self.assertEqual(res.returncode, 0, res.stderr)
        return out

    def test_preview_apply_reload_and_sync(self):
        run = make_project_run(self, _files(), name="20260101-000000-relink")
        work = run.project_files("work")
        name = str(run.path)
        rc, out, _ = run_cli(["pcb", "sync", name, "fix", "--dry-run"])
        collisions = [b for b in leading_json(out)["blockers"] if b["kind"] == "reference_collision"]
        self.assertEqual((rc, {b["ref"] for b in collisions}), (2, {"R101", "R201", "U1", "J1"}))
        self.assertTrue(all("kai pcb relink" in b["reason"] for b in collisions))

        before = tree(run.path)
        preview = self.cli(0, "relink", name, "fix")
        self.assertEqual(preview["rejected"], [])
        after = {c["ref"]: tuple(c["after"].values()) for c in preview["candidates"]}
        self.assertIn(after.pop("U1"), [(f"/{s}", "/", "p.kicad_sch") for s in (SYM_U1A, SYM_U1B)])
        self.assertEqual(after, LINKS)
        self.assertEqual([c["ref"] for c in preview["candidates"] if c["locked"]], ["R101"])
        self.assertIn("preview", self.cli(2, "relink", name, "fix", "--apply", "0" * 64))
        self.assertEqual(non_side_changes(before, tree(run.path)), [])

        applied = self.cli(0, "relink", name, "fix", "--apply", preview["plan_sha256"])
        self.assertEqual((applied["changed"], applied["changes"], applied["blocking"]), (True, 0, []))
        self.assertEqual({m["ref"]: m["ops"] for m in applied["metadata_changes"]},
                         {ref: ["footprint_link"] for ref in ("R101", "R201", "U1", "J1")})
        locked = next(c["id"] for c in preview["candidates"] if c["locked"])
        self.assertEqual(applied["locked_metadata_changes"], [locked])
        self.assertTrue(any("locked footprint metadata" in w for w in applied["warnings"]))
        self.assertEqual([k for k in non_side_changes(before, tree(run.path)) if k.startswith("work/")], [])

        copy_pcb = pcb_io.resolve_board(run, "edit:fix")
        linked = {f["ref"]: (f["path"], f["sheetname"], f["sheetfile"]) for f in read_sync_meta(copy_pcb)["footprints"]}
        self.assertEqual(linked, {c["ref"]: tuple(c["after"].values()) for c in preview["candidates"]})
        self.assertEqual(self.forms(copy_pcb), self.forms(self.resaved(work["pcb"])))

        copied = core.sha256_file(copy_pcb)
        again = {"op": "footprint_link", "id": locked, "path": f"/{uid(0xBAD)}", "sheetname": "/", "sheetfile": ""}
        with self.assertRaisesRegex(BuildError, "already has a schematic link"):  # KiCad's side refuses it too
            pcb_build.build(run, "fix", {"schema": "kai.pcb-delta/1", "new_nets": [], "operations": [again],
                                         "input_hashes": pcb_io.input_hashes(run, copy_pcb)}, continue_edit=True)
        again = self.cli(0, "relink", name, "fix", "--continue")
        self.assertEqual((again["candidates"], again["rejected"], again["plan_sha256"], again["linked_footprints"]),
                         ([], [], None, 4))
        self.cli(2, "relink", name, "fix", "--continue", "--apply", preview["plan_sha256"])
        self.assertEqual(core.sha256_file(copy_pcb), copied)
        sync = self.cli(0, "sync", name, "fix", "--continue", "--dry-run")
        self.assertEqual((sync["blockers"], sync["matched_footprints"], sync["to_instantiate"]), ([], 4, []))
        self.assertEqual([u["ops"] for u in sync["to_update"]], [["footprint_fields"]] * 2)  # LCSC on R101 and R201

    def two_pin_run(self, name: str, drawn: dict, placed: list, wires=()):
        """A run whose schematic has the two-pin parts `drawn` {reference: (x, y, label of pin 1, of pin 2)}, 5.08 mm
        apart where they touch, and whose board has `placed` [(reference, linked reference or None, net 1, net 2)]."""
        body, ids = [], {}
        for i, (ref, (x, y, *labels)) in enumerate(drawn.items()):
            ids[ref] = uid(0xC000 + i)
            body.append(_sch_symbol("Local:R", ref, ref.rstrip("0123456789"), "TestLib:R_0402", ids[ref], x, y,
                                    pin_seed=0xC100 + 2 * i, root_uuid=ROOT))
            body += [_sch_label(label, x, y + dy, uid(0xC200 + 2 * i + (dy > 0)))
                     for label, dy in zip(labels, (-2.54, 2.54)) if label]
        body += [f'(wire (pts (xy {x1} {y}) (xy {x2} {y})) (stroke (width 0) (type default)) (uuid "{uid(0xC300 + i)}"))'
                 for i, (x1, x2, y) in enumerate(wires)]
        board = [f'(net {n} "{net}")' for net, n in EXTRA_NETS.items() if n >= 20] + [
            _board_fp(i, ref, ref.rstrip("0123456789"), "TestLib:R_0402", 10, 5 + 4 * i,
                      path=f"/{ids[link]}" if link else "",
                      pads_sexpr=_pads(0xC400 + 16 * i, ("1", -0.5, 0, one), ("2", 0.5, 0, two)))
            for i, (ref, link, one, two) in enumerate(placed, 1)]
        return make_project_run(self, {"p.kicad_pcb": kboard(*board, cutout=False), "p.kicad_pro": PRO_TEXT,
                                       "p.kicad_sch": _sch_doc(ROOT, [_lib_sym_r()], body), **lib_files()}, name=name)

    def test_renumbered_and_interchangeable_parts(self):
        # Two switches with a diode each, and two equal capacitors. The schematic numbers both pairs the other way round.
        run = self.two_pin_run(
            "20260101-000000-relink-renumbered",
            {"SW1": (50.8, 45.72, "A", None), "D2": (50.8, 50.8, None, "GND"), "SW2": (76.2, 45.72, "B", None),
             "D1": (76.2, 50.8, None, "GND"), "C2": (101.6, 50.8, "A", "GND"), "C1": (127, 50.8, "A", "GND")},
            [("SW1", "SW1", "A", "Net-(D1-Pad1)"), ("D1", None, "Net-(D1-Pad1)", "GND"),
             ("SW2", "SW2", "B", "Net-(D2-Pad1)"), ("D2", None, "Net-(D2-Pad1)", "GND"), ("C1", None, "A", "GND"),
             ("C2", None, "A", "GND")])
        before = tree(run.path)
        rc, out, err = run_cli(["pcb", "relink", str(run.path), "fix"])
        self.assertEqual(rc, 0, err)
        self.assertLessEqual(set(changed(before, tree(run.path))), {"work/proj/p.kicad_prl"})  # KiCad's local state
        preview = leading_json(out)
        self.assertEqual({r["ref"]: r["reasons"] for r in preview["rejected"]}, {
            f"D{i}": [{"kind": "net_members_mismatch", "nets": [
                {"net": f"Net-(D{i}-Pad1)", "only_on_board": [f"SW{i}.2"], "only_in_schematic": [f"SW{3 - i}.2"]}]}]
            for i in (1, 2)})
        self.assertEqual(equal_instances(preview["candidates"]), {"C1": ["C1", "C2"], "C2": ["C1", "C2"]})
        last = out.strip().splitlines()[-1]
        self.assertIn("Only the reference decides between equal parts for C1, C2.", last)
        self.assertIn("Still blocking sync: D1 (net_members_mismatch; may be D2), D2 (net_members_mismatch; may be D1).",
                      last)

    def test_edits_elsewhere_and_a_renumbered_part(self):
        """Four parts without a link beside linked ones: the schematic connects J2 to the net of D3 and A1, after which
        KiCad then names the net, to that of D4, swaps the pins of U1 on the net of R1 and calls D2 D9."""
        run = self.two_pin_run(
            "20260101-000000-relink-edits",
            {"SW2": (50.8, 45.72, "A", None), "D9": (50.8, 50.8, None, "GND"),
             "SW3": (76.2, 45.72, "A", None), "D3": (76.2, 50.8, None, "GND"), "J2": (86.36, 50.8, None, "GND"),
             "SW4": (101.6, 45.72, "A", None), "D4": (101.6, 50.8, None, "GND"), "A1": (111.76, 50.8, None, "GND"),
             "U1": (127, 50.8, "GND", "B"), "R1": (152.4, 50.8, "B", "GND")},
            [("SW2", "SW2", "A", "Net-(D2-Pad1)"), ("D2", None, "Net-(D2-Pad1)", "GND"),
             ("SW3", "SW3", "A", "Net-(D3-Pad1)"), ("D3", None, "Net-(D3-Pad1)", "GND"),
             ("J2", "J2", "unconnected-(J2-Pad1)", "GND"), ("SW4", "SW4", "A", "Net-(D4-Pad1)"),
             ("D4", None, "Net-(D4-Pad1)", "GND"), ("A1", "A1", "unconnected-(A1-Pad1)", "GND"),
             ("U1", "U1", "B", "GND"), ("R1", None, "B", "GND")],
            wires=((76.2, 86.36, 48.26), (101.6, 111.76, 48.26)))
        name = str(run.path)
        rc, out, err = run_cli(["pcb", "relink", name, "fix"])
        self.assertEqual(rc, 0, err)
        preview = leading_json(out)
        self.assertEqual({c["ref"]: [(p["board"], p["schematic"]) for p in c["evidence"]["renamed_nets"]]
                          for c in preview["candidates"]},
                         {"D3": [], "D4": [("Net-(D4-Pad1)", "Net-(A1-Pad1)")], "R1": []})
        self.assertEqual([(r["ref"], r["blocks_sync"], r["may_be"]) for r in preview["rejected"]], [("D2", False, ["D9"])])
        self.assertIn("may add their parts a second time: D2 (no_schematic_component; may be D9)", out)
        self.cli(0, "relink", name, "fix", "--apply", preview["plan_sha256"])
        # Without the hint the next sync would put a second diode beside D2.
        sync = self.cli(0, "sync", name, "fix", "--continue", "--dry-run")
        self.assertEqual(([i["ref"] for i in sync["to_instantiate"]], sync["extra_board_footprints"]), (["D9"], ["D2"]))

        board = pcb_io.resolve_board(run, "edit:fix")
        text = board.read_text(encoding="utf-8")
        self.assertEqual(text.count('"Reference" "D2"'), 1)
        board.write_text(text.replace('"Reference" "D2"', '"Reference" "D9"'), encoding="utf-8", newline="\n")
        preview = self.cli(0, "relink", name, "fix", "--continue")
        self.assertEqual((equal_instances(preview["candidates"]), preview["rejected"]), ({"D9": []}, []))
        self.cli(0, "relink", name, "fix", "--continue", "--apply", preview["plan_sha256"])
        # D9 still has the nets of D2, which KiCad reports. They were there before the link, and sync corrects them.
        sync = self.cli(0, "sync", name, "fix", "--continue")
        self.assertEqual((sync["blockers"], sync["to_instantiate"], sync["extra_board_footprints"]), ([], [], []))
        self.assertEqual(sync["parity"]["parity_count"], 0, sync["parity"])

    def test_stale_inputs_and_an_ambiguous_repeated_part(self):
        files = _files()
        run = make_project_run(self, files, name="20260101-000000-relink-stale")
        work, name = run.project_files("work"), str(run.path)
        digest = self.cli(0, "relink", name, "fix")["plan_sha256"]
        for path, old, new in ((work["pcb"], "(at 20 20 0)", "(at 20 21 0)"),
                               (work["pro"], '"min_clearance": 0.15', '"min_clearance": 0.16'),
                               (work["sch"].with_name("ch.kicad_sch"), "(at 50 50 0)", "(at 50 50 0) ")):
            with self.subTest(path.name):
                text = path.read_text(encoding="utf-8")
                self.assertIn(old, text)
                path.write_text(text.replace(old, new, 1), encoding="utf-8")
                self.assertIn("/apply", self.cli(2, "relink", name, "fix", "--apply", digest))
                path.write_text(text, encoding="utf-8")
        self.assertFalse((run.path / "scratch" / "edit" / "fix").exists())

        # KiCad's netlist keeps one U1 when both instances of a sheet hold a two-unit part of that reference.
        files["ch.kicad_sch"] = _channel(dual=("U7", "U7"))
        files["p.kicad_pcb"] = files["p.kicad_pcb"].replace('"Reference" "U1"', '"Reference" "U7"').replace(
            '(net 12 "unconnected-(U1B-B2-Pad4)") (uuid', '(net 3 "GND") (uuid').replace(
            '(net 2 "B") (uuid', '(net 3 "GND") (uuid').replace(
            f'(net 3 "GND") (uuid "{uid(0xB432)}")', f'(net 1 "A") (uuid "{uid(0xB432)}")')
        run = make_project_run(self, files, name="20260101-000000-relink-repeat")
        with tempfile.TemporaryDirectory() as tmp:
            nl = pcb_sync._export_fresh_netlist(run.project_files("work")["sch"], Path(tmp), 120.0)
        self.assertEqual(sum(c["ref"] == "U7" for c in nl["components"]), 1)
        preview = self.cli(0, "relink", str(run.path), "fix")
        self.assertEqual({r["ref"]: r["reasons"] for r in preview["rejected"]}, {"U7": [{
            "kind": "ambiguous_schematic_reference",
            "paths": sorted(f"/{sheet}/{uid(n)}" for sheet in (CH_A, CH_B) for n in (0xB105, 0xB106))}]})
        self.assertEqual({c["ref"] for c in preview["candidates"]}, {"R101", "R201", "J1"})


if __name__ == "__main__":
    unittest.main()
