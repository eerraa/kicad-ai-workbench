"""Regression tests for the nets and position-file flags `kai pcb sync` plans: one NC net per copper land, the board's
position-file exclusions and `new_nets` of the operations that survive the preflight."""
from __future__ import annotations

import copy
import csv
import itertools
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kai import (core, library, pcb_build, pcb_contract, pcb_io, pcb_nc_lands, pcb_query, pcb_sync,  # noqa: E402
                 schematic)
from kai import board as kai_board  # noqa: E402
import test_phase2_sync_and_intent as fx  # noqa: E402

uid = fx.uid
NC = "unconnected-(X1-UNUSED-Pad7)"
TOL = 0.005
FP, PATH = uid(0x20), "/" + uid(0x21)


def pad(n, x, net="", *, y=10.0, number="7", w=0.6, h=0.5, layer="F.Cu", polygons=None):
    out = fx._synth_pad(uid(0x100 + n), FP, number, net, x, y, w=w, h=h, layer=layer)
    if polygons is not None:
        out["copper"] = {layer: polygons}
    return out


def drilled(n, x, net="", *, size=0.6, drill=0.3, ring=True, layers=("F.Cu", "B.Cu")):
    """A round plated pad with a hole on several layers; without `ring` its copper is not flashed."""
    hole = {"shape": "circle", "pos": [x, 10.0], "size": [drill, drill], "rotation": 0.0}
    land = pcb_query.drill_shape({**hole, "size": [size, size]}, TOL).difference(pcb_query.drill_shape(hole, TOL))
    rings = [{"outer": list(map(list, land.exterior.coords))[:-1],
              "holes": [list(map(list, r.coords))[:-1] for r in land.interiors]}]
    return {**pad(n, x, net), "kind": "thru_hole", "plated": True, "drill": hole,
            "layers": list(layers), "copper": {layer: rings if ring else [] for layer in layers}}


def members(groups):
    """Lands as sets of the pad numbers given to pad()."""
    return sorted(sorted(int(p["id"].replace("-", ""), 16) & 0xFF for p in land) for land in groups)


def component(ref="X1", path=PATH, *, fmt="sexpr", props=(), footprint="TestLib:R_0402"):
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "n"
        if fmt == "xml":
            file.write_text(
                f'<export><components><comp ref="{ref}"><value>10k</value><footprint>{footprint}</footprint>'
                f'<tstamps>{path[1:]}</tstamps>' + "".join(f'<property name="{p}"/>' for p in props)
                + "</comp></components></export>", encoding="utf-8")
            return schematic.parse_netlist(file)["components"][0]
        file.write_text(
            f'(export (components (comp (ref "{ref}") (value "10k") (footprint "{footprint}") (tstamps "{path[1:]}") '
            + " ".join(f'(property (name "{p}"))' for p in props) + ")))", encoding="utf-8")
        return schematic.parse_sexpr_netlist(file)["components"][0]


def netlist(comps, pins):
    """pins: {(ref, pin): net}."""
    return {"components": comps, "nets": [{"name": net, "nodes": [{"ref": ref, "pin": pin, "type": "passive"}]}
                                          for (ref, pin), net in pins.items()]}


def plan(pads=(), pins=None, *, comps=None, tracks=(), nets=(), flags=None, proj=ROOT, selector="work", **kwargs):
    """The sync plan of one existing footprint X1 (when it has pads or flags) and the given components."""
    pads = list(pads)
    on_board = bool(pads) or flags is not None
    geometry = fx._synth_geometry(
        footprints=[fx._synth_fp_geom(FP, "X1")] if on_board else [], pads=pads, tracks=tracks,
        nets=sorted({"", "GND", *nets, *(p["net"] for p in pads), *(t["net"] for t in tracks)}))
    meta = [fx._synth_fp_meta(FP, "X1", path=PATH, **(flags or {}), pads=[
        {"id": p["id"], "number": p["number"], "net": p["net"], "geometry": "g", "clearance": None} for p in pads])]
    pins = {("X1", "7"): NC} if pins is None else pins
    return pcb_sync._compute_plan(
        selector=selector, proj_dir=proj, pro_path=None, sch=ROOT / "synthetic.kicad_sch",
        pcb=ROOT / "synthetic.kicad_pcb", hashes=geometry["provenance"]["input_hashes"],
        nl=netlist([component()] if comps is None else comps, pins), geometry=geometry,
        sync_meta={"footprints": meta if on_board else []}, net_tie_groups={},
        routed_pads=pcb_sync._routed_pad_map(geometry), **kwargs)


def pad_nets(plan_):
    return {op["id"]: op["net"] for op in plan_.delta["operations"] if op["op"] == "pad_net"}


def applied(pads, plan_):
    ops = pad_nets(plan_)
    return [{**p, "net": ops.get(p["id"], p["net"])} for p in pads]


def kinds(plan_):
    return sorted(b["kind"] for b in plan_.blockers)


class LandTest(unittest.TestCase):
    def lands(self, *pads, **kwargs):
        """lands() of the pads, the same in every order."""
        found = [members(pcb_nc_lands.lands(list(order), TOL, **kwargs)[0]) for order in itertools.permutations(pads)]
        self.assertTrue(all(groups == found[0] for groups in found), found)
        return found[0]

    def test_contact_is_transitive_and_separate_lands_stay_separate(self):
        self.assertEqual(self.lands(pad(1, 10), pad(2, 10.5), pad(3, 11), pad(4, 13)), [[1, 2, 3], [4]])

    def test_certain_gap_and_shared_edge(self):
        self.assertEqual(self.lands(pad(1, 10), pad(2, 10.6125)), [[1], [2]])
        self.assertEqual(self.lands(pad(1, 10), pad(2, 10.5, w=0.4)), [[1, 2]])
        self.assertEqual(pcb_nc_lands.lands([pad(1, 10), pad(2, 10.6125)], TOL)[1:], ([], []))
        # KiCad's outlines stay up to 5.61 um inside the pads, so pads that touch can be 11.2 um apart here.
        self.assertEqual(len(pcb_nc_lands.lands([pad(1, 10), pad(2, 10.6112)], TOL)[2]), 1)

    def test_gap_within_the_extraction_error_is_undecided_until_the_nets_tell(self):
        for a, b, expected in ((NC, NC, [[1, 2]]), (NC, NC + "_1", [[1], [2]])):
            with self.subTest(nets=(a, b)):
                groups, assumed, undecided = pcb_nc_lands.lands([pad(1, 10, a), pad(2, 10.608, b)], TOL)
                self.assertEqual((members(groups), len(assumed), undecided), (expected, 1, []))
        _, assumed, undecided = pcb_nc_lands.lands([pad(1, 10), pad(2, 10.608, NC)], TOL)
        self.assertEqual((assumed, undecided),
                         ([], [{"pads": [uid(0x101), uid(0x102)], "layer": "F.Cu", "gap_mm": 0.008}]))
        # A third pad that touches both settles it.
        self.assertEqual(self.lands(pad(1, 10), pad(2, 10.608), pad(3, 10.3, y=10.4)), [[1, 2, 3]])

    def test_overlapping_bounds_are_no_contact(self):
        corner = [{"outer": [[9, 9], [11, 9], [11, 9.2], [9.2, 9.2], [9.2, 11], [9, 11]], "holes": []}]
        self.assertEqual(self.lands(pad(1, 10, polygons=corner), pad(2, 10.3, y=10.4)), [[1], [2]])

    def test_opposite_faces_join_only_through_a_plated_pad(self):
        front, back = pad(1, 10), pad(2, 10, layer="B.Cu")
        self.assertEqual(self.lands(front, back), [[1], [2]])
        self.assertEqual(self.lands(front, back, drilled(3, 10.1)), [[1, 2, 3]])
        # Its barrel is copper where the ring is not flashed.
        self.assertEqual(self.lands(front, back, drilled(3, 10.1, ring=False)), [[1, 2, 3]])


class NcNetTest(unittest.TestCase):
    def assert_clean(self, plan_):
        self.assertEqual((plan_.blockers, plan_.delta["operations"], plan_.delta["new_nets"]), ([], [], []))

    def repaired(self, pads, pins=None, *, tracks=(), nets=()):
        """The nets after a sync, the same for every pad order, after which a second sync has nothing to do."""
        results = []
        for order in itertools.permutations(pads):
            first = plan(order, pins, tracks=tracks, nets=nets)
            self.assertEqual(first.blockers, [])
            after = applied(order, first)
            self.assertEqual(first.delta["new_nets"],
                             sorted({p["net"] for p in after} - {p["net"] for p in pads} - set(nets)))
            self.assert_clean(plan(after, pins, tracks=tracks, nets=nets))
            results.append({int(p["id"][-2:], 16): p["net"][len(NC):] for p in after})
        self.assertTrue(all(r == results[0] for r in results), results)
        return dict(sorted(results[0].items()))

    def test_valid_names_are_kept(self):
        for nets in (("", "", "_1"), ("_1", "_1", ""), ("_4", "_4", "_2")):
            a, b, c = (NC + n for n in nets)
            with self.subTest(nets=nets):
                self.assert_clean(plan([pad(1, 10, a), pad(2, 10.2, b), pad(3, 13, c)]))
        self.assert_clean(plan([pad(1, 10, NC + "_1")]))

    def test_a_split_land_gets_one_name(self):
        self.assertEqual(self.repaired([pad(1, 10, NC), pad(2, 10.2, NC + "_1")]), {1: "", 2: ""})
        # The land whose name needs no change keeps it.
        self.assertEqual(self.repaired([pad(1, 10, NC), pad(2, 10.2, NC + "_1"), pad(3, 13, NC)]),
                         {1: "_1", 2: "_1", 3: ""})

    def test_separate_lands_get_separate_names(self):
        self.assertEqual(self.repaired([pad(1, 10), pad(2, 10.2), pad(3, 13)], nets=[NC + "_1"]),
                         {1: "", 2: "", 3: "_2"})
        self.assertEqual(self.repaired([pad(1, 10, NC + "_1"), pad(2, 13, NC + "_1")]), {1: "_1", 2: ""})

    def test_name_on_routed_copper_wins(self):
        track = fx._synth_track(uid(0x700), NC + "_3", 10.45, 10, 10.45, 14)
        self.assertEqual(self.repaired([pad(1, 10, NC), pad(2, 10.2, NC + "_3"), pad(3, 9.9, NC)], tracks=[track]),
                         {1: "_3", 2: "_3", 3: "_3"})

    def test_separate_lands_joined_by_a_track_stay_refused(self):
        track = fx._synth_track(uid(0x700), NC, 10, 10, 13, 10)
        refused = plan([pad(1, 10, NC), pad(2, 13, NC)], tracks=[track])
        self.assertEqual(kinds(refused), ["routed_pad_net_split"])
        self.assertEqual((refused.blockers[0]["target_net"], refused.delta["new_nets"]), (NC + "_1", []))

    def test_touching_pads_of_two_unused_pins_stay_refused(self):
        other = "unconnected-(X1-OTHER-Pad8)"
        refused = plan([pad(1, 10), pad(2, 10.2, number="8")], {("X1", "7"): NC, ("X1", "8"): other})
        self.assertEqual(kinds(refused), ["net_tie_conflict"])

    def test_undecided_contact_is_refused_unless_the_nets_already_answer(self):
        refused = plan([pad(1, 10), pad(2, 10.608)])
        self.assertEqual(kinds(refused), ["nc_land_undecided"])
        blocker = refused.blockers[0]
        self.assertEqual((blocker["ref"], blocker["pad_number"], blocker["net"], blocker["pairs"]), (
            "X1", "7", NC, [{"pads": [uid(0x101), uid(0x102)], "layer": "F.Cu", "gap_mm": 0.008}]))
        self.assertEqual((refused.delta["operations"], refused.delta["new_nets"]), ([], []))
        for second in ("", "_1"):
            with self.subTest(second=second):
                kept = plan([pad(1, 10, NC), pad(2, 10.608, NC + second)])
                self.assert_clean(kept)
                self.assertEqual(len([w for w in kept.warnings if "X1.7" in w and "0.008 mm" in w]), 1, kept.warnings)

    def test_a_second_pair_stays_undecided_beside_one_that_its_nets_answer(self):
        """What is left after the remedy for the first pair only."""
        for second, says in ((NC + "_1", "separate lands"), (NC, "one land")):
            refused = plan([pad(1, 6, NC), pad(2, 6.608, second), pad(3, 10), pad(4, 10.608)])
            self.assertEqual(kinds(refused), ["nc_land_undecided"])
            self.assertEqual([p["pads"] for p in refused.blockers[0]["pairs"]], [[uid(0x103), uid(0x104)]])
            self.assertEqual((len(refused.warnings), refused.delta["operations"]), (1, []))
            self.assertIn(says, refused.warnings[0])
        both = plan([pad(1, 6), pad(2, 6.608), pad(3, 10), pad(4, 10.608)]).blockers[0]
        self.assertEqual(len(both["pairs"]), 2)
        self.assertIn("and 1 more in `pairs`", both["reason"])

    def test_the_undecided_blocker_names_the_commands_that_end_it(self):
        for selector, build in (("work", "`kai pcb build <run> <label> --spec"),
                                ("edit:s", "`kai pcb build <run> s --continue --spec")):
            reason = plan([pad(1, 10), pad(2, 10.608)], selector=selector).blockers[0]["reason"]
            self.assertIn(build, reason)
            self.assertIn("`kai pcb sync <run> " + ("s" if selector != "work" else "<label>") + " --continue`", reason)

    def test_a_pair_told_apart_by_its_nets_keeps_them(self):
        """What the remedy of nc_land_undecided leaves: a close pair with nets and a separate land with one of them."""
        for far, (a, b) in itertools.product((7, 13), (("", ""), ("", "_1"))):
            with self.subTest(far=far, pair=(a, b)):
                pads = [pad(1, 10, NC + a), pad(2, 10.608, NC + b), pad(3, far, NC)]
                free = "_1" if a == b else "_2"
                self.assertEqual(self.repaired(pads), {1: a, 2: b, 3: free})
                warned = plan(pads).warnings
                self.assertEqual(len(warned), 1)
                self.assertIn("one land" if a == b else "separate lands", warned[0])

    def test_a_pair_next_to_a_routed_land_of_the_same_name_stays_apart(self):
        track = fx._synth_track(uid(0x700), NC, 7, 10, 7, 14)
        for number in ("7", "8"):  # also when the pair belongs to two stacked pins
            pads = [pad(1, 10, NC), pad(2, 10.608, NC + "_1", number=number), pad(3, 7, NC)]
            self.assertEqual(self.repaired(pads, self.STACKED if number == "8" else None, tracks=[track]),
                             {1: "_2", 2: "_1", 3: ""})

    def test_touching_pads_with_tracks_of_their_own_keep_their_nets(self):
        """What an earlier sync gave touching pads: one name each, by now on routed copper. KiCad accepts it."""
        tracks = [fx._synth_track(uid(0x700), NC, 10, 10, 6, 10),
                  fx._synth_track(uid(0x701), NC + "_1", 10.5, 10, 10.5, 6)]
        pads = [pad(1, 10, NC), pad(2, 10.5, NC + "_1"), pad(3, 13, NC + "_2")]
        kept = plan(pads, tracks=tracks)
        self.assert_clean(kept)
        self.assertEqual(len(kept.warnings), 1)
        for text in ("X1.7", uid(0x101), uid(0x102), NC + "_1"):
            self.assertIn(text, kept.warnings[0])
        self.assertNotIn("short", kept.warnings[0])
        # A pad of that land without copper of its own follows the land, and no other land gets a name it holds.
        self.assertEqual(self.repaired([*pads[:2], pad(4, 10.25, NC + "_4", y=10.4), pad(3, 13)], tracks=tracks),
                         {1: "", 2: "_1", 3: "_2", 4: ""})

    def test_touching_pads_on_one_track_stay_refused(self):
        track = fx._synth_track(uid(0x700), NC, 10, 10, 10.5, 10)
        refused = plan([pad(1, 10, NC), pad(2, 10.5, NC + "_1")], tracks=[track])
        self.assertEqual([(b["kind"], b["pad_id"]) for b in refused.blockers], [("routed_pad_net_split", uid(0x102))])

    # Pins 7 and 8 stacked under one no-connect flag. The netlist gives them one net, KiCad's own board update one name
    # per pad. Unlike pads of one number they are compared by DRC: separate names on touching pads are a short.
    STACKED = {("X1", "7"): NC, ("X1", "8"): NC}

    def test_separate_pads_of_stacked_pins_get_separate_names(self):
        self.assertEqual(self.repaired([pad(1, 10, NC), pad(2, 13, NC, number="8")], self.STACKED), {1: "", 2: "_1"})
        self.assertEqual(self.repaired([pad(1, 10), pad(2, 13, number="8"), pad(3, 16), pad(4, 19, number="8")],
                                       self.STACKED), {1: "", 2: "_1", 3: "_2", 4: "_3"})

    def test_touching_pads_of_stacked_pins_get_one_name(self):
        self.assertEqual(self.repaired([pad(1, 10, NC), pad(2, 10.5, NC + "_1", number="8")], self.STACKED),
                         {1: "", 2: ""})

    def test_stacked_pins_routed_with_their_net_keep_it(self):
        track = fx._synth_track(uid(0x700), NC, 10, 10, 13, 10)
        pads = [pad(1, 10, NC), pad(2, 13, NC, number="8")]
        self.assert_clean(plan(pads, self.STACKED, tracks=[track]))
        # Separate pads of one number on that track stay refused.
        refused = plan([*pads, pad(3, 11.5, NC)], self.STACKED, tracks=[track])
        self.assertEqual(kinds(refused), ["routed_pad_net_split"])

    def test_touching_pads_of_stacked_pins_on_tracks_of_their_own_are_called_a_short(self):
        tracks = [fx._synth_track(uid(0x700), NC, 10, 10, 6, 10),
                  fx._synth_track(uid(0x701), NC + "_1", 10.5, 10, 10.5, 6)]
        pads = [pad(1, 10, NC), pad(2, 10.5, NC + "_1", number="8")]
        kept = plan(pads, self.STACKED, tracks=tracks)
        self.assert_clean(kept)
        self.assertEqual(len(kept.warnings), 1)
        self.assertIn("different nets touch: give these pads and their tracks one net", kept.warnings[0])
        # A third pad of that land gets no net that adds a short.
        refused = plan([*pads, pad(3, 10.25, y=10.4)], self.STACKED, tracks=tracks)
        self.assertEqual(kinds(refused), ["net_tie_conflict"])

    def test_undecided_contact_of_stacked_pins_names_both(self):
        refused = plan([pad(1, 10), pad(2, 10.608, number="8")], self.STACKED)
        self.assertEqual([(b["kind"], b["pad_number"]) for b in refused.blockers], [("nc_land_undecided", "7/8")])


class NewNetsTest(unittest.TestCase):
    TOUCHING = [pad(1, 10, "A", number="1"), pad(2, 10.2, "A", number="2")]

    def test_rejected_net_is_only_in_the_blocker(self):
        refused = plan(self.TOUCHING, {("X1", "1"): "A", ("X1", "2"): "NEW"})
        self.assertEqual(refused.delta["new_nets"], [])
        self.assertIn("NEW", {p["target_net"] for p in refused.blockers[0]["shorts"][0]["pads"]})

    def test_net_shared_with_a_surviving_operation_stays(self):
        pads = [*self.TOUCHING, pad(3, 13, number="3")]
        refused = plan(pads, {("X1", "1"): "A", ("X1", "2"): "NEW", ("X1", "3"): "NEW"}, comps=[
            component(props=("dnp",))])
        self.assertEqual(kinds(refused), ["net_tie_conflict"])
        self.assertEqual(pad_nets(refused), {uid(0x103): "NEW"})
        self.assertEqual(refused.delta["new_nets"], ["NEW"])
        self.assertIn("footprint_flags", {op["op"] for op in refused.delta["operations"]})

    def test_routed_net_tie_blocker_names_the_rejected_net(self):
        track = fx._synth_track(uid(0x700), "A", 10, 10, 10, 14)
        geometry = fx._synth_geometry(footprints=[fx._synth_fp_geom(FP, "X1")], pads=[
            pad(1, 10, "A", number="1"), pad(2, 10.5, "", number="2")], tracks=[track])
        meta = fx._synth_fp_meta(FP, "X1", path=PATH, is_net_tie=True, pads=[
            {"id": p["id"], "number": p["number"], "net": p["net"], "geometry": "g", "clearance": None}
            for p in geometry["pads"]])
        refused = pcb_sync._compute_plan(
            selector="work", proj_dir=ROOT, pro_path=None, sch=ROOT / "s.kicad_sch", pcb=ROOT / "s.kicad_pcb",
            hashes=geometry["provenance"]["input_hashes"], geometry=geometry, sync_meta={"footprints": [meta]},
            nl=netlist([component()], {("X1", "1"): "A", ("X1", "2"): "NEW"}),
            net_tie_groups={FP: [{"1", "2"}]}, routed_pads={uid(0x101): {"tracks": [track["id"]], "vias": []}})
        self.assertEqual(kinds(refused), ["net_tie_conflict"])
        self.assertEqual((refused.blockers[0]["target_net"], refused.delta["new_nets"]), ("NEW", []))


class NewPartTest(unittest.TestCase):
    """New footprints: the template's pads as KiCad extracts them (here synthetic, below live)."""

    A, B, APART = (0.0, 0.0), (0.2, 0.0), (3.0, 0.0)

    def template(self, pads, *, attr="smd"):
        """`pads` as (number, x, y, type, layers)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        proj = Path(tmp.name)
        (proj / "TestLib.pretty").mkdir()
        (proj / "fp-lib-table").write_text(fx.FP_LIB_TABLE, encoding="utf-8")
        (proj / "TestLib.pretty" / "Part.kicad_mod").write_text(
            f'(footprint "Part" (version 20240108) (generator "kai_test") (layer "F.Cu") (attr {attr})'
            + "".join(f'(pad "{number}" {kind} rect (at {x} {y}) (size 0.6 0.5) (drill 0.3) (layers "{layers}" "F.Mask"))'
                      for number, x, y, kind, layers in pads) + ")",
            encoding="utf-8")
        return proj

    def plan(self, xy, pins=None, *, props=(), attr="smd", fmt="sexpr", numbers=None, kind="smd", layers="F.Cu"):
        numbers = numbers or ["7"] * len(xy)
        proj = self.template([(n, x, y, kind, layers) for n, (x, y) in zip(numbers, xy, strict=True)], attr=attr)
        self.loads = []

        def template_pads(templates):
            self.loads.append([t["fp_name"] for t in templates])
            pads = [pad(i, x, y=y, number=n) for i, (n, (x, y)) in enumerate(zip(numbers, xy))]
            return {t["mod_sha256"]: pads for t in templates}

        return plan(comps=[component("X2", "/" + uid(0x31), footprint="TestLib:Part", props=props, fmt=fmt)],
                    pins={("X2", "7"): NC} if pins is None else pins, proj=proj, template_pads=template_pads,
                    resolver=library.FootprintResolver(proj, None, user_config=proj / "none"))

    def test_names_follow_the_lands_in_the_pad_order_of_the_template(self):
        for xy in itertools.permutations((self.A, self.APART, self.B)):
            with self.subTest(xy=xy):
                new = self.plan(xy)
                self.assertEqual(new.blockers, [])
                item = new.delta["operations"][0]["item"]
                self.assertEqual(dict(zip(xy, item["pad_nc_nets"]["7"], strict=True)),
                                 {self.A: NC, self.B: NC, self.APART: NC + "_1"})
                self.assertEqual((item["pad_nets"], new.delta["new_nets"]), ({}, [NC, NC + "_1"]))
                self.assertEqual(self.loads, [["Part"]])

    def test_kicad_is_not_started_without_an_unused_pin_of_several_pads(self):
        self.assertEqual(self.plan([self.A]).delta["operations"][0]["item"]["pad_nets"], {"7": NC})
        self.assertEqual(self.loads, [])
        self.assertEqual(self.plan([self.A, self.B], {("X2", "7"): "GND"}).blockers, [])
        self.assertEqual(self.loads, [])

    def test_stacked_pins_get_a_name_per_land(self):
        new = self.plan([self.A, self.APART, self.B], {("X2", "7"): NC, ("X2", "8"): NC, ("X2", "9"): NC},
                        numbers=["7", "8", "9"])
        self.assertEqual(new.blockers, [])
        self.assertEqual(new.delta["operations"][0]["item"]["pad_nc_nets"], {"7": [NC], "8": [NC + "_1"], "9": [NC]})
        self.assertEqual(self.loads, [["Part"]])
        # Two pads of one pin that only a pad of the other joins are one land.
        new = self.plan([self.A, (0.8, 0.0), (0.4, 0.0)], {("X2", "7"): NC, ("X2", "8"): NC}, numbers=["7", "7", "8"])
        self.assertEqual(new.delta["operations"][0]["item"]["pad_nc_nets"], {"7": [NC, NC], "8": [NC]})

    def test_undecided_contact_refuses_the_part(self):
        refused = self.plan([self.A, (0.608, 0.0)])
        self.assertEqual(kinds(refused), ["nc_land_undecided"])
        self.assertEqual((refused.blockers[0]["ref"], refused.blockers[0]["fpid"]), ("X2", "TestLib:Part"))
        self.assertIn("more than 0.012 mm apart", refused.blockers[0]["reason"])
        self.assertEqual((refused.delta["operations"], refused.delta["new_nets"], refused.to_instantiate), ([], [], []))

    def test_every_copper_layer_name_of_kicad_counts(self):
        for layers in ("*.Cu", "F&B.Cu", "*In.Cu", "In2.Cu", "Inner2.Cu", "B.Cu"):
            with self.subTest(layers=layers):
                new = self.plan([self.A, self.APART], kind="thru_hole", layers=layers)
                self.assertEqual(new.blockers, [])
                self.assertEqual(new.delta["operations"][0]["item"]["pad_nc_nets"], {"7": [NC, NC + "_1"]})
        # No copper, or a pad without plating, whose number KiCad drops on load.
        for kind, layers in (("smd", "F.Paste"), ("smd", "F&B.Mask"), ("np_thru_hole", "*.Cu")):
            with self.subTest(kind=kind, layers=layers):
                self.assertEqual(kinds(self.plan([self.A], kind=kind, layers=layers)), ["missing_footprint_pad"])

    def test_position_file_default_is_the_template_attribute(self):
        # KiCad 5 wrote `virtual` for a part that is in neither the position file nor the BOM.
        for fmt, attr, props in itertools.product(("sexpr", "xml"), ("smd", "smd exclude_from_pos_files", "virtual"),
                                                  ((), ("exclude_from_pos_files",))):
            with self.subTest(fmt=fmt, attr=attr, props=props):
                item = self.plan([self.A], attr=attr, props=props, fmt=fmt).delta["operations"][0]["item"]
                self.assertEqual(item["flags"], {"dnp": False, "exclude_from_bom": False, "board_only": False,
                                                 "exclude_from_pos_files": attr != "smd" or bool(props)})


class PositionPolicyTest(unittest.TestCase):
    def test_absence_is_unknown_in_both_formats(self):
        for fmt in ("xml", "sexpr"):
            with self.subTest(fmt=fmt):
                self.assertIsNone(component(fmt=fmt)["exclude_from_pos_files"])
                self.assertIs(component(fmt=fmt, props=("exclude_from_pos_files",))["exclude_from_pos_files"], True)

    def test_absence_keeps_the_board_flag_and_presence_sets_it(self):
        # A fitted part and a bare probe pattern differ in nothing the plan may use.
        for fmt, excluded, stated in itertools.product(("xml", "sexpr"), (False, True), (False, True)):
            with self.subTest(fmt=fmt, excluded=excluded, stated=stated):
                result = plan([pad(1, 10, NC)], flags={"exclude_from_pos_files": excluded}, comps=[
                    component(fmt=fmt, props=("exclude_from_pos_files",) if stated else ())])
                self.assertEqual(result.blockers, [])
                self.assertEqual([op.get("flags") for op in result.delta["operations"]],
                                 [{"exclude_from_pos_files": True}] if stated and not excluded else [])
                self.assertEqual(result.kept_position_exclusions, ["X1"] if excluded and not stated else [])

    def test_other_flags_still_follow_the_schematic(self):
        result = plan([pad(1, 10, NC)], flags={"exclude_from_pos_files": True, "dnp": True, "exclude_from_bom": True})
        self.assertEqual([op["flags"] for op in result.delta["operations"]], [{"dnp": False, "exclude_from_bom": False}])
        result = plan([pad(1, 10, NC)], comps=[component(props=("dnp", "exclude_from_bom"))])
        self.assertEqual([op["flags"] for op in result.delta["operations"]], [{"dnp": True, "exclude_from_bom": True}])


class InstantiatedLandTest(unittest.TestCase):
    """What verify_changes accepts of the saved and reloaded board for a new part with an unused pin."""

    def unmet(self, names, nets, xs=(10.0, 13.0, 10.2), numbers=None):
        numbers = numbers or ["7"] * len(xs)
        pads = [pad(i, x, net, number=n) for i, (x, net, n) in enumerate(zip(xs, nets, numbers, strict=True))]
        before = fx._synth_geometry(nets=["", "GND"])
        # KiCad saves pads in an order of its own.
        after = fx._synth_geometry(footprints=[fx._synth_fp_geom(FP, "X1")], pads=pads[::-1],
                                   nets=sorted({"", "GND", *nets}))
        ops = [{"op": "instantiate_footprint", "item": {"ref": "X1", "pos": [10.0, 10.0], "rotation": 0.0, "side": "F",
                                                        "pad_nets": {}, "pad_nc_nets": {
                                                            n: [net for net, m in zip(names, numbers) if m == n]
                                                            for n in sorted(set(numbers))}}}]
        delta = {"new_nets": sorted(set(names)), "operations": ops}
        entries = [{"id": FP, "pad_ids": [p["id"] for p in pads], "geometry_ids": [FP, *(p["id"] for p in pads)]}]
        try:
            pcb_build.verify_changes(before, after, delta, [FP], generated_entries=entries)
        except pcb_build.BuildError as exc:
            return f"{exc.path}: {exc.reason}"
        return None

    def test_names_must_sit_on_their_pads(self):
        one = NC + "_1"
        self.assertIsNone(self.unmet((NC, one, NC), (NC, one, NC)))
        self.assertIn("/item/pad_nc_nets/7", self.unmet((NC, one, NC), (NC, NC, one)))
        self.assertIn("/item/pad_nc_nets/7", self.unmet((NC, one), (NC, one, one)))

    def test_lands_are_judged_over_all_pins_of_the_net(self):
        one, other = NC + "_1", "unconnected-(X1-OTHER-Pad8)"
        bridged = {"xs": (10.0, 10.5, 11.0), "numbers": ["7", "8", "7"]}
        self.assertIsNone(self.unmet((NC, NC, NC), (NC, NC, NC), **bridged))
        self.assertIn("one land", self.unmet((NC, one, NC), (NC, one, NC), **bridged))
        apart = {"xs": (10.0, 13.0), "numbers": ["7", "8"]}
        self.assertIsNone(self.unmet((NC, one), (NC, one), **apart))
        self.assertIn("separate lands", self.unmet((NC, NC), (NC, NC), **apart))
        # Another unused net has lands of its own.
        names = (NC, one, other)
        self.assertIsNone(self.unmet(names, names, xs=(10.0, 13.0, 16.0), numbers=["7", "7", "8"]))

    def test_a_delta_of_an_earlier_version_is_valid_or_clearly_refused(self):
        names = (NC, NC + "_1")
        self.assertIsNone(self.unmet(names, names, (10.0, 13.0)))
        refused = self.unmet(names, names, (10.0, 10.2))
        self.assertIn("one land", refused)
        self.assertIn("kai pcb sync", refused)
        self.assertIn("separate lands", self.unmet((NC, NC), (NC, NC), (10.0, 13.0)))
        # A gap the extraction cannot judge may carry either reading.
        for nets in ((NC, NC), names):
            self.assertIsNone(self.unmet(nets, nets, (10.0, 10.608)))

    def test_the_saved_format_is_unchanged(self):
        item = {"ref": "X1", "value": "v", "fpid": "L:P", "path": PATH, "pretty_dir": "C:/L.pretty", "fp_name": "P",
                "mod_sha256": "a" * 64, "pos": [1, 1], "rotation": 0, "side": "F", "fields": {},
                "flags": dict.fromkeys(pcb_sync._FLAG_KEYS, False), "pad_nets": {},
                "pad_nc_nets": {"7": [NC, NC + "_1"]}}
        geometry = fx._synth_geometry()
        pcb_contract.validate_delta({"schema": pcb_contract.DELTA_SCHEMA, "new_nets": [NC, NC + "_1"],
                                     "input_hashes": dict(geometry["provenance"]["input_hashes"]),
                                     "operations": [{"op": "instantiate_footprint", "item": item}]}, geometry)


@unittest.skipUnless(fx.KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class NcLandAndPositionLiveTest(unittest.TestCase):
    # (x, y, layer) of the pads "1", in file order: two overlapping, one apart, one on the other face.
    PADS = ((-1.0, -0.6, "F.Cu"), (1.5, 1.2, "F.Cu"), (-1.0, -0.3, "F.Cu"), (-1.0, -0.45, "B.Cu"))
    ROOT_ID, SYM = uid(0xA001), uid(0xA011)

    def module(self, order=range(4), attr="smd"):
        # The pad "1" on paste alone is no copper and takes no net.
        return ('(footprint "Compound" (version 20240108) (generator "kai_test") (layer "F.Cu") '
                f'(attr {attr})'
                '(fp_text reference "REF**" (at 0 -2.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))'
                '(fp_text value "Compound" (at 0 2.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))'
                + "".join('(pad "1" smd roundrect (at {} {}) (size 0.6 0.5) (layers "{}") (roundrect_rratio 0.25))'
                          .format(*self.PADS[i]) for i in order)
                + '(pad "1" smd rect (at -1 -0.45) (size 0.3 0.3) (layers "F.Paste"))'
                '(pad "2" smd roundrect (at 1.5 -0.6) (size 0.6 0.5) (layers "F.Cu") (roundrect_rratio 0.25)))\n')

    def run_with(self, board="", *, module=None, pos_token="", stacked=False):
        """R1 with pin 1 unused and pin 2 on GND; `stacked` puts a pin 3 on pin 1 and its no-connect flag."""
        library_symbol, pins = fx._lib_sym_r(), ("1", "2")
        if stacked:
            pin = next(line for line in library_symbol.splitlines() if '(number "1"' in line)
            library_symbol = library_symbol.replace(pin, pin + pin.replace('(number "1"', '(number "3"'))
            pins = ("1", "2", "3")
        symbol = fx._sch_symbol("Local:R", "R1", "10k", "TestLib:Compound", self.SYM, 50, 50, pin_seed=0xA020, pins=pins,
                                root_uuid=self.ROOT_ID).replace("(in_bom yes)", "(in_bom yes) " + pos_token)
        sch = fx._sch_doc(self.ROOT_ID, [library_symbol], [
            symbol, f'(no_connect (at 50 47.46) (uuid "{uid(0xA030)}"))', fx._sch_label("GND", 50, 52.54, uid(0xA031))])
        return fx.make_project_run(self, {
            "p.kicad_pcb": fx.kboard(*([board] if board else []), cutout=False), "p.kicad_pro": fx.PRO_TEXT,
            "p.kicad_sch": sch, **fx.lib_files(), "TestLib.pretty/Compound.kicad_mod": module or self.module()})

    def board_part(self, nets, attrs="smd", at=PADS, numbers="1111111"):
        codes = {net: 20 + i for i, net in enumerate(dict.fromkeys(nets))}
        pads = "".join(
            f'(pad "{number}" smd roundrect (at {x} {y}) (size 0.6 0.5) (layers "{layer}") (roundrect_rratio 0.25) '
            + (f'(net {codes[net]} "{net}") ' if net else "") + f'(uuid "{uid(0xA041 + i)}"))'
            for i, ((x, y, layer), net, number) in enumerate(zip(at, nets, numbers)))
        pads += ('(pad "2" smd roundrect (at 1.5 -0.6) (size 0.6 0.5) (layers "F.Cu") (roundrect_rratio 0.25) '
                 f'(net 3 "GND") (uuid "{uid(0xA051)}"))')
        return fx._board_fp(1, "R1", "10k", "TestLib:Compound", 15, 15, path=f"/{self.SYM}", pads_sexpr=pads, attrs=attrs)

    def nc_names(self, run, label):
        """The nets of the pads "1" with copper on the saved copy, in PADS order, wherever and however it is placed."""
        board = pcb_io.resolve_board(run, f"edit:{label}")
        script = ("import json, sys, pcbnew\n"
                  "fp = next(iter(pcbnew.LoadBoard(sys.argv[1]).GetFootprints()))\n"
                  "if fp.IsFlipped(): fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)\n"
                  "fp.SetOrientationDegrees(0)\n"
                  "print(json.dumps([[round(p.GetFPRelativePosition().x / 1e6, 3), round(p.GetFPRelativePosition().y / 1e6, 3),"
                  " 'F.Cu' if p.IsOnLayer(pcbnew.F_Cu) else 'B.Cu', p.GetNetname()]"
                  " for p in fp.Pads() if p.GetNumber() == '1' and p.IsOnCopperLayer()]))\n")
        rc, out, err, _ = core.run_cmd([core.KICAD_PY, "-c", script, board], timeout=120)
        self.assertEqual(rc, 0, err)
        found = {(x, y, layer): net for x, y, layer, net in json.loads(out.strip().splitlines()[-1])}
        self.assertEqual(set(found), set(self.PADS))
        return [found[p] for p in self.PADS]

    def assert_second_sync_is_a_no_op(self, run, label):
        again = pcb_sync.sync(run, label, continue_edit=True)
        self.assertTrue(again.ok, again.plan.blockers)
        self.assertEqual((again.changed, again.plan.delta["operations"], again.plan.delta["new_nets"]), (False, [], []))
        return again

    BASE = "unconnected-(R1-Pad1)"

    def test_new_part_in_two_pad_orders_and_on_the_back(self):
        expected = [self.BASE, self.BASE + "_2", self.BASE, self.BASE + "_1"]
        for label, order, attr, placed in (("file", range(4), "smd", ["R1"]),
                                           ("turned", (3, 1, 2, 0), "smd exclude_from_pos_files", [])):
            with self.subTest(order=label):
                run = self.run_with(module=self.module(order, attr))
                out = pcb_sync.sync(run, label)
                self.assertTrue(out.ok, out.plan.blockers)
                self.assertEqual((self.nc_names(run, label), self.placed(run, label)), (expected, placed))
                self.assertEqual((out.parity["parity_count"], out.parity["unconnected_count"]), (0, 0))
                self.assert_second_sync_is_a_no_op(run, label)
        # The same operation, placed on the back and turned.
        delta = copy.deepcopy(out.plan.delta)
        delta["operations"][0]["item"].update(side="B", rotation=90.0, pos=[20.0, 15.0])
        pcb_build.build(run, "back", delta)
        self.assertEqual(self.nc_names(run, "back"), expected)
        self.assert_second_sync_is_a_no_op(run, "back")
        # What an earlier version planned: one name per pad. The two touching pads refuse it.
        delta["operations"][0]["item"]["pad_nc_nets"]["1"] = names = [self.BASE + s for s in ("", "_1", "_2", "_3")]
        delta["new_nets"] = sorted(names)
        with self.assertRaisesRegex(pcb_build.BuildError, "one land"):
            pcb_build.build(run, "old", delta)

    def test_existing_part(self):
        names = [self.BASE + s for s in ("", "_1", "_3", "_2")]
        run = self.run_with(self.board_part(names) + f'(gr_text "caf\u00e9" (at 30 20) (layer "F.SilkS") '
                            f'(uuid "{uid(0xA060)}") {fx.FONT})', pos_token="(in_pos_files no)")
        board = run.project_files("work")["pcb"]  # another tool wrote its text in Latin-1, which KiCad loads
        board.write_bytes(board.read_bytes().replace("\u00e9".encode(), b"\xe9"))
        out = pcb_sync.sync(run, "land")
        self.assertTrue(out.ok, out.plan.blockers)
        self.assertEqual([(op["id"], op.get("net", op.get("flags"))) for op in out.plan.delta["operations"]
                          if op["op"] != "footprint_meta"],
                         [(uid(0x20020), {"exclude_from_pos_files": True}), (uid(0xA043), self.BASE)])
        self.assertEqual(self.nc_names(run, "land"), [names[0], names[1], names[0], names[3]])
        self.assertEqual(self.placed(run, "land"), [])
        self.assertEqual((out.parity["parity_count"], out.parity["unconnected_count"]), (0, 0))
        self.assert_second_sync_is_a_no_op(run, "land")

    def nets_by_number(self, run, label):
        """{pad number: nets of its pads in the order of their UUIDs} of R1 on the saved copy."""
        meta = fx.read_sync_meta(pcb_io.resolve_board(run, f"edit:{label}"))
        pads = next(fp for fp in meta["footprints"] if fp["ref"] == "R1")["pads"]
        out = {}
        for p in sorted(pads, key=lambda p: p["id"]):
            out.setdefault(p["number"], []).append(p["net"])
        return out

    TEXTS = ('(fp_text reference "REF**" (at 0 -2.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))'
             '(fp_text value "Compound" (at 0 4.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))')

    def test_new_part_in_older_format_with_stacked_pins(self):
        # Pads of the stacked pins 1 and 3: one of each touching, the others apart, one on KiCad 5's `F&B.Cu`.
        run = self.run_with(stacked=True, module=(
            '(footprint "Compound" (version 20221018) (generator "kai_test") (layer "F.Cu") (attr virtual)' + self.TEXTS +
            '(pad "1" smd rect (at -2 0) (size 0.6 0.5) (layers "F.Cu"))'
            '(pad "1" thru_hole circle (at -2 2) (size 1.2 1.2) (drill 0.6) (layers "F&B.Cu" "*.Mask"))'
            '(pad "3" smd rect (at -2 0.4) (size 0.6 0.5) (layers "F.Cu"))'
            '(pad "3" smd rect (at -4 0) (size 0.6 0.5) (layers "F.Cu"))'
            # One piece of copper in which the pad of pin 3 joins the two of pin 1.
            '(pad "1" smd rect (at -2 -2) (size 0.6 0.5) (layers "F.Cu"))'
            '(pad "3" smd rect (at -1.5 -2) (size 0.6 0.5) (layers "F.Cu"))'
            '(pad "1" smd rect (at -1 -2) (size 0.6 0.5) (layers "F.Cu"))'
            '(pad "2" smd rect (at 2 0) (size 0.6 0.5) (layers "F.Cu")))\n'))
        out = pcb_sync.sync(run, "old")
        self.assertTrue(out.ok, out.plan.blockers)
        nets = self.nets_by_number(run, "old")
        self.assertEqual((sorted(nets["1"]), sorted(nets["3"]), nets["2"]), (
            [self.BASE + s for s in ("_1", "_1", "_2", "_3")], [self.BASE + s for s in ("", "_1", "_2")], ["GND"]))
        self.assertEqual((out.parity["parity_count"], out.parity["unconnected_count"]), (0, 0))
        self.assertNotIn("shorting_items", self.drc_types(run, "old"))
        self.assertEqual(self.placed(run, "old"), [])
        self.assert_second_sync_is_a_no_op(run, "old")

    def test_new_part_with_an_overlap_smaller_than_the_extraction_error(self):
        # The pads overlap by 0.3 um; KiCad's outlines of them are 10.3 um apart.
        run = self.run_with(module=(
            '(footprint "Compound" (version 20240108) (generator "kai_test") (layer "F.Cu") (attr smd)' + self.TEXTS +
            "".join(f'(pad "1" smd circle (at {xy} {xy}) (size 0.552 0.552) (layers "F.Cu"))' for xy in (0, 0.390111)) +
            '(pad "2" smd rect (at 2 0) (size 0.6 0.5) (layers "F.Cu")))\n'))
        self.assertEqual(kinds(pcb_sync.sync(run, "gap", dry_run=True).plan), ["nc_land_undecided"])

    def test_the_remedy_for_undecided_pads(self):
        """Beside a footprint without Datasheet and Description and with a property as KiCad 7 wrote it."""
        hole = (f'(footprint "Mech:Hole" (layer "F.Cu") (uuid "{uid(0xA061)}") (at 30 20) (attr board_only)'
                f'(property "Reference" "H1" (at 0 0 0) (layer "F.SilkS") (uuid "{uid(0xA062)}") {fx.FONT})'
                f'(property "Value" "Hole" (at 0 0 0) (layer "F.Fab") (uuid "{uid(0xA063)}") {fx.FONT})'
                '(property "Note" "plain")'
                '(pad "" np_thru_hole circle (at 0 0) (size 2 2) (drill 2) (layers "*.Cu" "*.Mask")'
                f' (uuid "{uid(0xA064)}")))')
        one = self.BASE + "_1"
        at = ((-3, 0, "F.Cu"), (0, 0, "F.Cu"), (0.608, 0, "F.Cu"), (0, 3, "F.Cu"), (0.608, 3, "F.Cu"))
        run = self.run_with(self.board_part((self.BASE, "", "", self.BASE + "_4", self.BASE + "_5"), at=at) + hole)
        rc, out, err = fx.run_cli(["pcb", "sync", str(run.path), "s", "--dry-run"])
        blocked = fx.leading_json(out)  # the nets of the second pair answer, those of the first do not
        self.assertEqual((rc, [(b["kind"], len(b["pairs"])) for b in blocked["blockers"]]),
                         (2, [("nc_land_undecided", 1)]))
        self.assertEqual(len([w for w in blocked["warnings"] if "separate lands" in w]), 1, err)
        pcb_build.build(run, "s", {
            "schema": pcb_contract.DELTA_SCHEMA, "new_nets": [one],
            "input_hashes": pcb_io.input_hashes(run, run.project_files("work")["pcb"]),
            "operations": [{"op": "pad_net", "id": uid(0xA042), "net": self.BASE},
                           {"op": "pad_net", "id": uid(0xA043), "net": one}]})
        out = pcb_sync.sync(run, "s", continue_edit=True)
        self.assertTrue(out.ok, out.plan.blockers)
        self.assertEqual(len([w for w in out.warnings if "separate lands" in w]), 2, out.warnings)
        self.assertEqual(self.nets_by_number(run, "s")["1"], [
            self.BASE + "_2", self.BASE, one, self.BASE + "_4", self.BASE + "_5"])
        self.assertEqual((out.parity["parity_count"], out.parity["unconnected_count"]), (0, 0))
        self.assert_second_sync_is_a_no_op(run, "s")

    def test_touching_pads_with_tracks_of_their_own(self):
        names = [self.BASE + s for s in ("", "_1", "_2")]
        tracks = "".join(f'(segment (start {x} 15) (end {x} {y}) (width 0.15) (layer "F.Cu") (net {net}) (uuid "{uid(n)}"))'
                         for x, y, net, n in ((14.85, 18, 20, 0xA071), (15.7, 12, 21, 0xA072)))
        at = ((0, 0, "F.Cu"), (0.55, 0, "F.Cu"), (-3, 0, "F.Cu"))
        run = self.run_with("".join(f'(net {20 + i} "{net}")' for i, net in enumerate(names))
                            + self.board_part(names, at=at) + tracks)
        out = pcb_sync.sync(run, "keep")
        self.assertTrue(out.ok, out.plan.blockers)
        self.assertEqual(len([w for w in out.warnings if "tracks or vias carry" in w]), 1, out.warnings)
        self.assertEqual(self.nets_by_number(run, "keep")["1"], names)
        self.assertEqual((out.parity["parity_count"], out.parity["unconnected_count"]), (0, 0))
        self.assertNotIn("shorting_items", self.drc_types(run, "keep"))

    def test_stacked_pins_beside_routed_copper(self):
        """Pins 1 and 3 on one unused net: a close pair told apart by its nets, one of which a routed land needs, and
        two touching pads with a track each."""
        base = self.BASE
        tracks = "".join(
            f'(segment (start {start}) (end {end}) (width 0.15) (layer "F.Cu") (net {net}) (uuid "{uid(n)}"))'
            for start, end, net, n in (("12 15", "12 18", 20, 0xA071), ("14 17", "14 21", 22, 0xA072),
                                       ("14.5 17", "18 17", 23, 0xA073)))
        at = ((-3, 0, "F.Cu"), (0, 0, "F.Cu"), (0.608, 0, "F.Cu"), (-1, 2, "F.Cu"), (-0.5, 2, "F.Cu"))
        nets = [base, base, base + "_1", base + "_2", base + "_3"]
        run = self.run_with(self.board_part(nets, at=at, numbers="11313") + tracks, stacked=True)
        out = pcb_sync.sync(run, "s")
        self.assertTrue(out.ok, out.plan.blockers)
        self.assertEqual(self.nets_by_number(run, "s"), {
            "1": [base, base + "_4", base + "_2"], "3": [base + "_1", base + "_3"], "2": ["GND"]})
        for text in ("separate lands", "different nets touch: give these pads and their tracks one net"):
            self.assertEqual(len([w for w in out.warnings if text in w]), 1, out.warnings)
        self.assertEqual((out.parity["parity_count"], out.parity["unconnected_count"], out.build.blocking), (0, 0, []))
        self.assertIn("shorting_items", self.drc_types(run, "s"))
        self.assert_second_sync_is_a_no_op(run, "s")

    def drc_types(self, run, label):
        with tempfile.TemporaryDirectory() as tmp:
            kai_board.run_drc(pcb_io.resolve_board(run, f"edit:{label}"), Path(tmp), "types")
            return {v["type"] for v in core.read_json(Path(tmp) / "drc-types.raw.json")["violations"]}

    def placed(self, run, label):
        """References in KiCad's own position file of the copy."""
        board = pcb_io.resolve_board(run, f"edit:{label}")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "pos.csv"
            rc, _, err, _ = core.run_cmd([core.KICAD_CLI, "pcb", "export", "pos", "--format", "csv", "--output", out, board],
                                         timeout=120)
            self.assertEqual(rc, 0, err)
            with open(out, encoding="utf-8", newline="") as fh:
                return [row["Ref"] for row in csv.DictReader(fh)]

    def test_board_exclusion_is_kept_until_it_is_cleared(self):
        run = self.run_with(self.board_part([self.BASE + s for s in ("", "_1", "", "_2")], "smd exclude_from_pos_files"))
        out = pcb_sync.sync(run, "keep")
        self.assertTrue(out.ok, out.plan.blockers)
        self.assertEqual((out.plan.kept_position_exclusions, self.placed(run, "keep")), (["R1"], []))
        # An explicit clear, which later syncs keep as well.
        copy_board = pcb_io.resolve_board(run, "edit:keep")
        clear = {"schema": pcb_contract.DELTA_SCHEMA, "input_hashes": pcb_io.input_hashes(run, copy_board), "new_nets": [],
                 "operations": [{"op": "footprint_flags", "id": fx.read_sync_meta(copy_board)["footprints"][0]["id"],
                                 "flags": {"exclude_from_pos_files": False}}]}
        pcb_build.build(run, "keep", clear, continue_edit=True)
        self.assertEqual(self.placed(run, "keep"), ["R1"])
        self.assertEqual(self.assert_second_sync_is_a_no_op(run, "keep").plan.kept_position_exclusions, [])
        self.assertEqual(self.placed(run, "keep"), ["R1"])


if __name__ == "__main__":
    unittest.main()
