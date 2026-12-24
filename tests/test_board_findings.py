"""Tests for kai.board_findings: rule areas that restrict less and pad lands cut by the edge or foreign holes.

Unit tests use synthetic facts. The KiCad-backed tests (skipped without KiCad 10) build synthetic boards, change them
with pcbnew and read them through kicad_ops, then run the acceptance gate on one of them.
"""
import copy
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import acceptance, board_findings, comparison, core, edit  # noqa: E402
from kai.board import board_facts, integrity  # noqa: E402
from kai.run import Run  # noqa: E402
from test_acceptance import (  # noqa: E402
    GateStubs, KICAD, facts, fp, kboard, kfp, knpth, kseg, kvia, pviol, temp_run, uid, via,
)

ALL = ("no_tracks", "no_vias", "no_pads", "no_zone_fills", "no_footprints")


def square(x0, y0, x1, y1):
    return [[[[x0, y0], [x1, y0], [x1, y1], [x0, y1]]]]


def area(id_, outline, forbids=("no_vias",), layers=("F.Cu",), name="RF", local=None):
    rec = {"id": id_, "net": "", "layers": list(layers), "priority": 0, "keepout": True, "name": name,
           "outline_sha1": json.dumps(outline), "outline": outline, "fill": {},
           "rules": {k: k in forbids for k in ALL}}
    return rec if local is None else dict(rec, outline_local=local)


def changes(before, after, **kw):
    return board_findings.rule_area_changes(facts(zones=before), facts(zones=after, **kw))


class RuleAreaTest(unittest.TestCase):
    def test_cleared_flag_lost_layer_and_shrunk_outline_are_relaxed(self):
        base = area("k1", square(0, 0, 2, 2), ("no_vias", "no_tracks"), ("F.Cu", "B.Cu"))
        got = changes([base], [area("k1", square(0, 0, 2, 2), ("no_tracks",), ("F.Cu", "B.Cu"))],
                      vias=[via("v", "GND", (1, 1)), via("w", "A", (9, 9))])
        self.assertEqual([(g["forbids"], g["layer"], g["area_mm2"]) for g in got["relaxed"][0]["lost"]],
                         [("vias", "F.Cu", 4.0), ("vias", "B.Cu", 4.0)])
        self.assertEqual(got["relaxed"][0]["now_there"], ["via GND at (1, 1)"])
        self.assertIn("rule area 'RF' [k1] of the board restricts less", got["relaxed"][0]["text"])
        got = changes([base], [area("k1", square(0, 0, 2, 2), ("no_vias", "no_tracks"), ("F.Cu",))])
        self.assertEqual({(g["forbids"], g["layer"]) for g in got["relaxed"][0]["lost"]},
                         {("vias", "B.Cu"), ("tracks", "B.Cu")})
        got = changes([base], [area("k1", square(0, 0, 2, 1.5), ("no_vias", "no_tracks"), ("F.Cu", "B.Cu"))])
        self.assertEqual({g["area_mm2"] for g in got["relaxed"][0]["lost"]}, {1.0})

    def test_tightened_and_covered_areas_are_no_relaxation(self):
        base = area("k1", square(0, 0, 2, 2))
        for after in ([area("k1", square(0, 0, 3, 2))], [area("k1", square(0, 0, 2, 2), ("no_vias", "no_pads"))],
                      [area("k2", square(-1, -1, 5, 5), name="wide")]):
            got = changes([base], after)
            self.assertEqual((got["relaxed"], len(got["changed"])), ([], 1), after)

    def test_redrawn_moved_and_deleted_areas(self):
        base = area("k1", square(0, 0, 2, 2))
        self.assertFalse(any(changes([base], [area("k9", square(0, 0, 2, 2))]).values()))
        self.assertFalse(any(changes([base, dict(base, id="k2")],
                                     [dict(base, id="k8"), dict(base, id="k9")]).values()))
        moved = changes([base], [area("k1", square(1, 0, 3, 2))])["relaxed"]
        self.assertEqual(moved[0]["lost"], [{"forbids": "vias", "layer": "F.Cu", "area_mm2": 2.0}])
        gone = changes([base], [])["relaxed"][0]
        self.assertIsNone(gone["after"])
        self.assertIn("was removed", gone["text"])
        self.assertEqual(len(changes([], [base])["added"]), 1)

    def test_a_renamed_area_is_named(self):
        got = changes([area("k1", square(0, 0, 2, 2))], [area("k1", square(0, 0, 2, 2), name="RF2")])
        self.assertEqual((got["relaxed"], [e["name_lost"] for e in got["changed"]]), ([], ["RF"]))

    def test_areas_of_one_name_stay_distinguishable(self):
        pair = [area("k1", square(0, 0, 2, 2)), area("k2", square(5, 0, 7, 2))]
        there = [via(f"v{i}", "GND", (0.2 * i, 1)) for i in range(1, 9)]
        texts = [e["text"] for e in changes(pair, [], vias=there)["relaxed"]]
        self.assertEqual(len(set(texts)), 2)
        self.assertIn(" and 3 more", texts[0])

    def test_copied_components_with_the_same_child_ids(self):
        def part(id_, ref, x, forbids=("no_vias",), zones=True):
            local = square(1, 1, 3, 2)
            own = area("z1", square(x + 1, 1, x + 3, 2), forbids, local=local)
            return dict(fp(id_, ref, (x, 0), 0), zones=[own] if zones else [])
        base = facts(fps=[part("f1", "J1", 0), part("f2", "J2", 10)])
        for cand, ref in ((facts(fps=[part("f1", "J1", 0, ()), part("f2", "J2", 10)]), "J1"),
                          (facts(fps=[part("f1", "J1", 0, zones=False), part("f2", "J2", 10)]), "J1"),
                          (facts(fps=[part("f1", "J1", 0), part("f2", "J2", 10, zones=False)]), "J2")):
            self.assertEqual([e["area"] for e in board_findings.rule_area_changes(base, cand)["relaxed"]],
                             [f"rule area 'RF' [z1] of {ref}"])

    def test_a_removed_copper_layer_has_nothing_left_to_restrict(self):
        def board(layers, on):
            part = dict(fp("f1", "J1", (0, 0), 0), layer="B.Cu")
            part["zones"] = [area("z1", square(0, 0, 2, 2), layers=on, local=square(0, -2, 2, 0))]
            return dict(facts(fps=[part]), copper_layers=layers)
        got = board_findings.rule_area_changes(board(["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], ("In2.Cu", "B.Cu")),
                                               board(["F.Cu", "B.Cu"], ("B.Cu",)))
        self.assertEqual((got["relaxed"], len(got["changed"])), ([], 1))

    def test_a_renamed_copper_layer_is_the_same_layer(self):
        def board(first, zones=(), ids=("F.Cu", "In1.Cu", "B.Cu")):
            return dict(facts(zones=list(zones)), copper_layers=[first, "GND", "B.Cu"], copper_ids=list(ids))
        old = board("F.Cu", [area("k1", square(0, 0, 2, 2))])
        same = board("Top", [area("k1", square(0, 0, 2, 2), layers=("Top",))])
        self.assertFalse(any(board_findings.rule_area_changes(old, same).values()))
        for zones in ([], [area("k1", square(0, 0, 2, 2), (), ("Top",))]):
            got = board_findings.rule_area_changes(old, board("Top", zones))
            self.assertEqual([(g["layer"], g["area_mm2"]) for g in got["relaxed"][0]["lost"]], [("Top", 4.0)])
        # In1.Cu, once named GND, is gone; In2.Cu has that name now
        got = board_findings.rule_area_changes(board("F.Cu", [area("k1", square(0, 0, 2, 2), layers=("GND",))]),
                                               board("F.Cu", ids=("F.Cu", "In2.Cu", "B.Cu")))
        self.assertEqual((got["relaxed"], len(got["changed"])), ([], 1))
        cut = [dict(lands(land(name, edge=1.0), side=name), copper_layers=[name, "B.Cu"], copper_ids=["F.Cu", "B.Cu"])
               for name in ("F.Cu", "Top")]
        got = board_findings.land_changes(*cut)
        self.assertEqual({k: len(v) for k, v in got.items()}, {"new": 0, "worse": 0, "unchanged": 1, "repaired": 0})

    def test_a_copy_with_the_same_child_ids_does_not_hide_a_deleted_area(self):
        def part(id_, ref, x, zones=True):
            own = area("z1", square(x + 1, 1, x + 3, 2), local=square(1, 1, 3, 2))
            return dict(fp(id_, ref, (x, 0), 0), zones=[own] if zones else [])
        for ref in ("J5", "J1"):
            got = board_findings.rule_area_changes(
                facts(fps=[part("f1", "J1", 0)]), facts(fps=[part("f1", "J1", 0, False), part("f5", ref, 10)]))
            self.assertEqual([e["area"] for e in got["relaxed"]], ["rule area 'RF' [z1] of J1"], ref)
            self.assertEqual(len(got["added"]), 1)

    def test_a_name_is_lost_only_where_no_area_of_that_name_is(self):
        old = area("k1", square(0, 0, 2, 2))
        for after, lost in ((area("k2", square(-1, -1, 3, 3)), None), (area("k2", square(0, 0, 1, 2)), "RF"),
                            (area("k2", square(-1, -1, 3, 3), layers=("B.Cu",)), "RF"),
                            (area("k2", square(-1, -1, 3, 3), name="other"), "RF")):
            got = changes([old], [after])
            self.assertEqual([e["name_lost"] for e in got["relaxed"] + got["changed"]], [lost], after)
        silk = [area("k1", square(0, 0, 2, 2), layers=()), area("k2", square(9, 9, 12, 12), layers=())]
        self.assertEqual([e["name_lost"] for e in changes(silk, silk[1:])["changed"]], ["RF"])

    def test_facts_without_outlines_fail_closed(self):
        base = area("k1", square(0, 0, 2, 2))
        old, new = dict(base, outline_sha1="a"), dict(base, outline_sha1="b")
        del old["outline"], new["outline"]
        self.assertEqual(changes([old], [new])["relaxed"][0]["lost"],
                         [{"forbids": "vias", "layer": "F.Cu", "area_mm2": None}])

    def test_area_of_a_component_is_judged_in_the_component_frame(self):
        def board(pos, rot, side, forbids=("no_vias",), fp_id="f1", ref="J1", zones=True):
            turn, layer = math.radians(rot), "F.Cu" if side == "F" else "B.Cu"
            local = square(1, 1, 3, 2)
            ring = []
            for x, y in local[0][0]:
                y = -y if side == "B" else y
                ring.append([pos[0] + y * math.sin(turn) + x * math.cos(turn),
                             pos[1] + y * math.cos(turn) - x * math.sin(turn)])
            part = dict(fp(fp_id, ref, pos, rot), layer=layer)
            part["zones"] = [area("z1", [[ring]], forbids, (layer,), local=local)] if zones else []
            return facts(fps=[part])
        base = board((10, 10), 0, "F")
        for where in (((20, 5), 0, "F"), ((10, 10), 17.3, "F"), ((8, 9), 200, "B")):
            self.assertFalse(any(board_findings.rule_area_changes(base, board(*where)).values()), where)
            cleared = board_findings.rule_area_changes(base, board(*where, forbids=("no_tracks",)))
            self.assertEqual([(g["layer"], g["area_mm2"]) for g in cleared["relaxed"][0]["lost"]],
                             [("F.Cu" if where[2] == "F" else "B.Cu", 2.0)])
        gone = board_findings.rule_area_changes(base, facts())
        self.assertEqual((len(gone["removed_with_owner"]), gone["relaxed"]), (1, []))
        # deleted from the part, or the part replaced by one without it, under the same reference
        for after in (board((20, 5), 0, "F", zones=False), board((20, 5), 0, "F", zones=False, fp_id="f2")):
            self.assertEqual(len(board_findings.rule_area_changes(base, after)["relaxed"]), 1)

    def test_integrity_reports_a_relaxed_area(self):
        base, cand = facts(zones=[area("k1", square(0, 0, 2, 2))]), facts(zones=[area("k1", square(0, 0, 2, 2), ())])
        self.assertTrue(integrity(base, copy.deepcopy(base), set())["ok"])
        self.assertEqual([i["type"] for i in integrity(base, cand, set())["issues"]], ["rule_areas_changed"])


def land(layer="F.Cu", edge=0.0, npth=0.0, plated=0.0, nominal=4.0, fragments=1, lost=(10.5, 9.5, 11, 10.5)):
    """`lost`: the lost region, by default the right-hand side of a pad at (10, 10)."""
    return {"layer": layer, "nominal_mm2": nominal, "edge_lost_mm2": edge, "npth_lost_mm2": npth, "lost": square(*lost),
            "plated_lost_mm2": plated, "retained_mm2": nominal - edge - npth,
            "cutters": [{"id": "h", "ref": "SW9", "pos": [1, 2], "size": [3, 3], "plated": False}] if npth else [],
            "fragments": [{"mm2": 1.0, "contacts": [{"id": "t", "kind": "track", "mm2": 0.1}] if i == 0 else []}
                          for i in range(fragments)]}


def lands(*records, number="1", side="F.Cu", pid="p1", type_="smd"):
    f = dict(fp("f1", "SW1", pads=((number, "A", pid),)), layer=side)
    f["pads"][0].update(type=type_, **({"land": list(records)} if records else {}))
    return facts(fps=[f])


class LandTest(unittest.TestCase):
    def test_new_worse_unchanged_and_repaired(self):
        whole, cut, more = lands(), lands(land(edge=1.0)), lands(land(edge=1.0, npth=0.5, fragments=2))
        got = board_findings.land_changes(whole, cut)
        self.assertEqual(got["new"][0]["text"],
                         "pad SW1.1 keeps 75 % of its F.Cu copper (was 100 %): board edge or cutout -1 mm2")
        got = board_findings.land_changes(cut, more)
        self.assertIn("non-plated hole of SW9 at (1, 2) -0.5 mm2; in 2 pieces, 1 without a track, via or zone fill of its net",
                      got["worse"][0]["text"])
        self.assertEqual(len(board_findings.land_changes(more, copy.deepcopy(more))["unchanged"]), 1)
        self.assertEqual(len(board_findings.land_changes(cut, whole)["repaired"]), 1)
        self.assertEqual(len(board_findings.land_changes(whole, lands(land(edge=5e-5)))["unchanged"]), 1)
        self.assertEqual(board_findings.board_changes(whole, cut)["findings"], [got_["text"] for got_ in
                         board_findings.land_changes(whole, cut)["new"]])

    def test_a_replaced_or_flipped_part_pairs_with_its_former_pads(self):
        base = lands(land(edge=1.0))
        self.assertEqual(len(board_findings.land_changes(base, lands(land(edge=1.0), pid="p9"))["unchanged"]), 1)
        self.assertEqual(len(board_findings.land_changes(base, lands(land("B.Cu", edge=1.0), side="B.Cu"))["unchanged"]),
                         1)

    def test_populations_stay_apart(self):
        self.assertEqual(len(board_findings.cut_lands(lands(land(plated=0.3)))["plated"]), 1)
        self.assertEqual(board_findings.board_changes(lands(), lands(land(plated=0.3)))["findings"], [])
        off = lands(land(edge=4.0))
        self.assertEqual(len(board_findings.cut_lands(off)["off_board"]), 1)
        off["footprints"][0]["pos"] = [-50, 0]  # its part was put off the board
        self.assertEqual(board_findings.board_changes(lands(), off)["findings"], [])
        for other in (lands(land(edge=1.0), number=""), lands(land(edge=1.0), type_="np_thru_hole")):
            self.assertEqual(len(board_findings.cut_lands(other)["unnumbered"]), 1)
            self.assertEqual(board_findings.board_changes(lands(), other)["findings"], [])

    def test_a_land_that_loses_all_its_copper_in_place_is_a_finding(self):
        for gone in (land(edge=4.0), land(npth=4.0)):
            found = board_findings.board_changes(lands(), lands(gone))["findings"]
            self.assertEqual([f.split(" of its")[0] for f in found], ["pad SW1.1 keeps 0 %"])
            self.assertEqual(board_findings.board_changes(lands(gone), lands(gone))["findings"], [])
        moved = lands(land(npth=4.0))
        moved["footprints"][0]["pos"] = [-50, 0]
        self.assertEqual(len(board_findings.board_changes(lands(), moved)["findings"]), 1)

    def test_a_part_placed_from_outside_the_board_is_judged_as_whole_before(self):
        parked = lands(land(edge=4.0))
        got = board_findings.land_changes(parked, lands(land(edge=1.0)))
        self.assertEqual([e["pad"] for e in got["new"]], ["SW1.1"])
        self.assertIn("(was 0 %)", got["new"][0]["text"])
        self.assertFalse(any(board_findings.land_changes(parked, lands()).values()))

    def test_a_first_outline_leaves_parked_parts_unplaced(self):
        base = dict(lands(), has_board_outline=False)
        self.assertFalse(any(board_findings.land_changes(base, lands(land(edge=4.0))).values()))
        self.assertEqual(len(board_findings.land_changes(base, lands(land(edge=1.0)))["new"]), 1)
        self.assertEqual(len(board_findings.land_changes(base, lands(land(npth=4.0)))["new"]), 1)

    def test_a_replaced_part_pairs_with_its_former_pads_although_a_copy_shares_their_ids(self):
        def part(id_, ref, pid):
            f = dict(fp(id_, ref, pads=(("1", "A", pid),)), layer="F.Cu")
            f["pads"][0].update(type="smd", land=[land(edge=1.0)])
            return f
        base = facts(fps=[part("f1", "J1", "p1"), part("f2", "J2", "p1")])
        for pid in ("p9", "p1"):
            got = board_findings.land_changes(base, facts(fps=[part("f9", "J1", pid), part("f2", "J2", "p1")]))
            self.assertEqual({k: len(v) for k, v in got.items()},
                             {"new": 0, "worse": 0, "unchanged": 2, "repaired": 0}, pid)

    def test_pads_of_one_number_pair_by_their_ids_before_their_order(self):
        def part(id_, ref, *pads):
            f = dict(fp(id_, ref, pads=[("1", "A", pid) for pid, _ in pads]), layer="F.Cu")
            for p, (_, cut) in zip(f["pads"], pads):
                x, y = p["pos"]
                p.update(type="smd", **({"land": [land(edge=1.0, lost=(x, y - 0.5, x + 0.5, y + 0.5))]} if cut else {}))
            return f
        twice = part("f1", "J1", ("a", False), ("a", True))
        got = board_findings.land_changes(facts(fps=[twice]), facts(fps=[part("f9", "J1", ("a", True), ("a", True))]))
        self.assertEqual((len(got["new"]), len(got["unchanged"])), (1, 0))
        copy_ = part("f2", "J2", ("a", False), ("b", False))
        base = facts(fps=[part("f1", "J1", ("a", True), ("b", False)), copy_])
        for pads, counts in (((("b", True), ("a", False)), (1, 0, 1)), ((("b", True),), (1, 0, 0)),
                             ((("b", False), ("a", True)), (0, 1, 0))):
            got = board_findings.land_changes(base, facts(fps=[part("f9", "J1", *pads), copy_]))
            self.assertEqual((len(got["new"]), len(got["unchanged"]), len(got["repaired"])), counts, pads)

    def test_a_cut_that_now_splits_the_land_is_worse(self):
        got = board_findings.land_changes(lands(land(edge=1.0)), lands(land(edge=1.0, fragments=2)))
        self.assertEqual(len(got["worse"]), 1)

    def test_another_cut_of_no_larger_area_is_named(self):
        old, npth = lands(land(edge=1.0)), land(npth=1.0)
        other = land(npth=1.0)
        other["cutters"] = [dict(other["cutters"][0], id="h2", ref="SW8")]
        for base, cand, why in (
                (old, lands(npth), "cut by something else than before"),
                (lands(npth), lands(other), "cut by something else than before"),
                (old, lands(land(edge=1.0, nominal=2.0)), "the pad is smaller than before (4 -> 2 mm2)"),
                (old, lands(land(edge=0.5, lost=(9, 9.5, 9.5, 10.5))), "cut at another place than before"),
                (old, lands({**land(edge=1.0), "lost": None}), "whether at the same place is not recorded")):
            with self.subTest(why):
                got = board_findings.board_changes(base, cand)
                self.assertEqual((len(got["lands"]["worse"]), len(got["findings"])), (1, 1))
                self.assertTrue(got["findings"][0].endswith("; " + why), got["findings"])
        renumbered = land(npth=1.0)
        renumbered["cutters"] = [dict(renumbered["cutters"][0], id="h9")]  # the same hole placed again
        for base, cand in ((old, lands(land(edge=0.5, lost=(10.75, 9.5, 11, 10.5)))),  # a part of the old cut
                           (lands(npth), lands(renumbered))):
            self.assertEqual(board_findings.board_changes(base, cand)["findings"], [])

    def test_a_cut_moves_with_its_part(self):
        base = lands(land(edge=1.0))
        for rot, layer, ring in ((0, "F.Cu", (30.5, 9.5, 31, 10.5)), (90, "F.Cu", (29.5, 9, 30.5, 9.5)),
                                 (180, "B.Cu", (29, 9.5, 29.5, 10.5))):
            f = dict(fp("f1", "SW1", pos=(30, 10), rot=rot, pads=(("1", "A", "p1"),)), layer=layer)
            f["pads"][0].update(type="smd", land=[land(layer, edge=1.0, lost=ring)])
            got = board_findings.land_changes(base, facts(fps=[f]))
            self.assertEqual((len(got["unchanged"]), got["worse"]), (1, []), (rot, layer))

    def test_a_one_piece_land_without_other_copper_says_so(self):
        bare = land(edge=1.0)
        bare["fragments"][0]["contacts"] = []
        self.assertTrue(board_findings.board_changes(lands(), lands(bare))["findings"][0].endswith(
            "-1 mm2; no track, via or zone fill of its net on it"))
        self.assertNotIn("no track", board_findings.board_changes(lands(), lands(land(edge=1.0)))["findings"][0])

    def test_newly_cut_unnumbered_pads_are_information(self):
        cut = lands(land(edge=1.0), number="")
        got = board_findings.board_changes(lands(number=""), cut)
        self.assertEqual((got["findings"], len(got["unnumbered_cut"])), ([], 1))
        self.assertIn("pad SW1 (unnumbered smd) keeps 75 %", got["unnumbered_cut"][0])
        self.assertEqual(board_findings.board_changes(cut, copy.deepcopy(cut))["unnumbered_cut"], [])

    def test_a_neighbour_change_does_not_mark_the_pad_as_changed_copper(self):
        self.assertEqual(comparison.affected_objects(lands(), lands(land(edge=1.0))), {})


class GateTest(unittest.TestCase):
    """Relaxed rule areas and cut lands need approval by name; a routed candidate is refused."""

    def gate(self, manual, excluded=None, **kw):
        g = GateStubs(self)
        g.excluded.update(excluded or {})
        files = {f"{tree}/proj/p{ext}": text for tree in ("original", "work", "scratch/edit/e1")
                 for ext, text in ((".kicad_pro", "{}"), (".kicad_pcb", "work-board"))}
        run_dir = temp_run(self, {**files, "scratch/edit/e1/proj/p.kicad_pcb": "cand-board"})
        base, cand = lands(), lands(land(edge=1.0))
        base["zones"], cand["zones"] = [area("k1", square(0, 0, 2, 2))], []
        g.facts.update({"work-board": base, "cand-board": cand})
        root = run_dir / "scratch/edit/e1"
        return acceptance.acceptance_gate(Run(run_dir), run_dir / "reports/acc", cand_pcb=root / "proj/p.kicad_pcb",
                                          **({"cand_root": root} if manual else {"targets": {"A"}}), **kw)

    def test_an_excluded_violation_whose_items_changed_is_judged_likewise(self):
        moved = pviol("hole_to_hole", ("a", 1, 1), ("b", 2, 1), description="min 0.25 mm; actual 0.1 mm")
        for manual in (True, False):
            res = self.gate(manual, excluded={"candidate": [moved]})
            found = (res["board_findings"] if manual else res["blocking"])[2:]
            self.assertEqual(len(found), 1)
            self.assertIn("excluded violation the current board does not have excluded: hole_to_hole", found[0])

    def test_a_manual_edit_lists_them_for_approval(self):
        res = self.gate(manual=True)
        self.assertEqual(res["blocking"], [])
        self.assertEqual([f.split(" ")[0] for f in res["board_findings"]], ["rule", "pad"])
        self.assertEqual(acceptance.gate_summary(res)["board_findings"], res["board_findings"])

    def test_a_routed_candidate_is_refused(self):
        res = self.gate(manual=False)
        self.assertEqual((len(res["blocking"]), res["board_findings"]), (2, []))


# --------------------------------------------------------------------------
# KiCad-backed
# --------------------------------------------------------------------------

def karea(n, name, points, layer="F.Cu", tracks="allowed", vias="not_allowed", pour="allowed"):
    pts = " ".join(f"(xy {x} {y})" for x, y in points)
    return (f'(zone (net 0) (net_name "") (layer "{layer}") (uuid "{uid(n)}") (name "{name}") (hatch edge 0.5) '
            f'(connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks {tracks}) (vias {vias}) '
            f'(pads allowed) (copperpour {pour}) (footprints allowed)) (fill (thermal_gap 0.5) '
            f'(thermal_bridge_width 0.5)) (polygon (pts {pts})))')


def with_area(footprint, n, name, points, **kw):
    """`footprint` text with a rule area of its own; KiCad stores its points in board coordinates."""
    assert footprint.endswith(")")
    return footprint[:-1] + karea(n, name, points, **kw) + ")"


CHANGE = '''
import json, sys
import pcbnew
from pathlib import Path
src, dst, steps = sys.argv[1], sys.argv[2], json.loads(Path(sys.argv[3]).read_text())
board = pcbnew.LoadBoard(src)
fps = {f.GetReference(): f for f in board.GetFootprints()}
zones = {z.GetZoneName(): z for z in list(board.Zones()) + [z for f in fps.values() for z in f.Zones()]}
for step in steps:
    kind, name = step[0], step[1]
    if kind == "allow_vias":
        zones[name].SetDoNotAllowVias(False)
    elif kind == "move":
        fps[name].SetPosition(pcbnew.VECTOR2I_MM(*step[2]))
    elif kind == "turn":
        fps[name].SetOrientationDegrees(step[2])
    elif kind == "flip":
        fps[name].Flip(fps[name].GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
    elif kind == "rename":
        board.SetLayerName(board.GetLayerID(name), step[2])
    elif kind == "delete":
        (fps[step[2]] if len(step) > 2 else board).Remove(zones[name])
pcbnew.SaveBoard(dst, board)
'''


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadBoardFindingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.dir = Path(cls.tmp.name)
        (cls.dir / "change.py").write_text(CHANGE, encoding="utf-8")

    def read(self, name, text):
        pcb = self.dir / f"{name}.kicad_pcb"
        pcb.write_text(text, encoding="utf-8")
        return pcb, board_facts(pcb, self.dir / f"{name}.json")

    def change(self, pcb, name, *steps):
        spec, dst = self.dir / f"{name}.steps", self.dir / f"{name}.kicad_pcb"
        spec.write_text(json.dumps(steps), encoding="utf-8")
        rc, out, err, _ = core.run_cmd([core.KICAD_PY, self.dir / "change.py", pcb, dst, spec], timeout=60)
        self.assertEqual(rc, 0, err or out)
        return board_facts(dst, self.dir / f"{name}.json")

    def test_rule_areas_of_board_and_components(self):
        pcb, base = self.read("areas", kboard(
            karea(1, "board area", [(2, 2), (6, 2), (6, 5), (2, 5)]),
            with_area(kfp(1, "J1", 12, 10), 2, "J1 area", [(11, 11), (14, 11), (14, 13), (11, 12)]),
            with_area(kfp(2, "J2", 32, 10), 3, "J2 area", [(31, 9), (33, 9), (33, 11)]).replace('"F.', '"B.'),
            kvia(9, "GND", 12.5, 11.6)))
        self.assertEqual({area["name"]: area["layers"] for area in board_findings.rule_areas(base)},
                         {"board area": ["F.Cu"], "J1 area": ["F.Cu"], "J2 area": ["B.Cu"]})
        for where in ([["move", "J1", [22, 15]]], [["turn", "J1", 17.3]], [["flip", "J1"]],
                      [["move", "J1", [22, 15]], ["turn", "J1", 33.7], ["flip", "J1"], ["flip", "J2"]]):
            moved = self.change(pcb, "moved", *where)
            self.assertFalse(any(board_findings.rule_area_changes(base, moved).values()), where)
        for n, ref, layer in ((2, "J1", "B.Cu"), (3, "J2", "F.Cu")):
            cleared = self.change(pcb, "cleared", ["allow_vias", f"{ref} area"], ["flip", ref])
            both = board_findings.rule_area_changes(base, cleared)
            self.assertEqual([(e["area"], [g["layer"] for g in e["lost"]]) for e in both["relaxed"]],
                             [(f"rule area '{ref} area' [{uid(n)[:8]}] of {ref}", [layer])])
            self.assertFalse(both["changed"] + both["added"] + both["removed_with_owner"])
            self.assertEqual([(m["ref"], m["flipped"]) for m in
                              edit.edit_changes(base, cleared)["footprints"]["moved"]], [(ref, True)])
        gone = board_findings.rule_area_changes(base, self.change(pcb, "gone", ["delete", "J1 area", "J1"],
                                                                  ["delete", "board area"]))
        self.assertEqual([(e["after"], e["now_there"]) for e in gone["relaxed"]],
                         [(None, []), (None, ["via GND at (12.5, 11.6)"])])

    def test_a_layer_rename_hides_no_deleted_area(self):
        pcb, base = self.read("rename", kboard(karea(1, "ANT", [(2, 2), (6, 2), (6, 5), (2, 5)])))
        only = board_findings.board_changes(base, self.change(pcb, "renamed", ["rename", "F.Cu", "Top"]))
        self.assertEqual((only["findings"], any(only["rule_areas"].values())), ([], False))
        both = self.change(pcb, "renamed-gone", ["rename", "F.Cu", "Top"], ["delete", "ANT"])
        self.assertEqual(both["copper_layers"][0], "Top")
        self.assertIn("was removed: vias no longer forbidden on Top (12 mm2)",
                      board_findings.board_changes(base, both)["findings"][0])

    def test_land_areas(self):
        hole = '(gr_circle (center 20 5) (end 20.3 5) (stroke (width 0.05) (type default)) (fill none) ' \
               f'(layer "Edge.Cuts") (uuid "{uid(0xE9)}"))'
        items = (
            kfp(1, "R1", 0, 10, pads=(("1", 0, 0, "A"),), size=(2, 2)),        # half off the left edge
            kfp(2, "R2", 20, 5, pads=(("1", 0, 0, "A"),), size=(2, 2)),        # cutout inside the land
            kfp(3, "R3", 10, 15, pads=(("1", 0, 0, "A"),), size=(2, 2)), knpth(4, "H1", 11, 15, 1),
            kfp(5, "R5", 10, 22, pads=(("1", 0, 0, "GND"),), size=(2, 2)), kvia(9, "GND", 10, 22),
            kfp(6, "R6", 25, 15, pads=(("1", 0, 0, "B"),), size=(2, 2)), kseg(10, "B", 25, 15, 28, 15),
            kfp(7, "R7", -10, 10, pads=(("1", 0, 0, "A"),), size=(2, 2)), knpth(8, "H2", -5, 5))
        _, plain = self.read("lands-plain", kboard(*items))
        _, got = self.read("lands", kboard(*items, hole))
        self.assertNotEqual(plain["outline_sha1"], got["outline_sha1"])
        nominal = 4 - (4 - math.pi) * 0.5 ** 2  # 2 x 2 mm with 0.5 mm corners
        cut = {x["pad"]: x for x in board_findings.cut_lands(got)["numbered"]}
        self.assertEqual(sorted(cut), ["R1.1", "R2.1", "R3.1"])
        self.assertAlmostEqual(cut["R1.1"]["edge_lost_mm2"], nominal / 2, delta=0.02)
        self.assertAlmostEqual(cut["R2.1"]["edge_lost_mm2"], math.pi * 0.09, delta=0.01)
        self.assertAlmostEqual(cut["R3.1"]["npth_lost_mm2"], math.pi * 0.25 / 2, delta=0.01)
        self.assertEqual([c["ref"] for c in cut["R3.1"]["cutters"]], ["H1"])
        others = board_findings.cut_lands(got)
        self.assertEqual([x["pad"] for x in others["plated"]], ["R5.1"])
        self.assertEqual([x["pad"] for x in others["off_board"]], ["R7.1"])
        self.assertEqual(board_findings.pads_outside(got), ["R2:1", "R7:1", "H2:(np_thru_hole)"])
        self.assertFalse([x for kind in others.values() for x in kind if x["pad"].startswith("H2")])
        self.assertEqual(board_findings.lands_checked(got), 6)
        self.assertEqual((cut["R1.1"]["shape"], cut["R1.1"]["size"]), ("roundrect", [2, 2]))
        changed = board_findings.board_changes(plain, got)
        self.assertTrue(changed["outline_changed"])
        self.assertEqual([x["pad"] for x in changed["lands"]["new"]], ["R2.1"])
        self.assertEqual(sorted(x["pad"] for x in changed["lands"]["unchanged"]), ["R1.1", "R3.1"])

    def test_a_cut_land_moved_along_or_across_the_board(self):
        turn = math.radians(17.3)
        pcb, base = self.read("cuts", kboard(
            kfp(1, "R1", 0, 10, pads=(("1", 0, 0, "A"),), size=(2, 2)),
            kfp(3, "R3", 10, 15, pads=(("1", 0, 0, "A"),), size=(2, 2)), knpth(4, "H1", 11, 15, 1)))
        with_hole = [["turn", "R3", 17.3], ["move", "H1", [10 + math.cos(turn), 15 - math.sin(turn)]], ["turn", "H1", 17.3]]
        for steps in ([["move", "R1", [0, 17]]], [["flip", "R1"], ["turn", "R1", 0]], [["turn", "R1", 180], ["move", "R1", [40, 12]]], with_hole):
            got = board_findings.board_changes(base, self.change(pcb, "same-cut", *steps))
            self.assertEqual((got["findings"], len(got["lands"]["unchanged"])), ([], 2), steps)
        for steps, pad in (([["move", "R1", [40, 10]]], "R1.1"), ([["turn", "R1", 90]], "R1.1"),
                           ([["move", "H1", [9, 15]]], "R3.1")):
            got = board_findings.board_changes(base, self.change(pcb, "other-cut", *steps))
            self.assertEqual([x["pad"] for x in got["lands"]["worse"]], [pad], steps)
            self.assertIn("cut at another place than before", got["findings"][0])

    def test_a_slot_that_splits_a_land_leaves_the_track_on_one_piece(self):
        slot = ('(gr_rect (start 24.9 13) (end 25.1 17) (stroke (width 0.05) (type default)) (fill none) '
                f'(layer "Edge.Cuts") (uuid "{uid(0xEA)}"))')
        _, got = self.read("split", kboard(
            kfp(6, "R6", 25, 15, pads=(("1", 0, 0, "B"),), size=(2, 2)), kseg(10, "B", 25.7, 15, 28, 15), slot))
        cut = board_findings.cut_lands(got)["numbered"]
        self.assertEqual([(x["fragments"], x["fragments_without_copper"]) for x in cut], [(2, 1)])

    def test_a_pad_under_another_pad_of_its_net_is_not_called_bare(self):
        """The facts do not record that contact, so the text may only speak of tracks, vias and zone fills."""
        _, got = self.read("stacked", kboard(
            kfp(1, "R1", 0, 10, pads=(("1", 0, 0, "A"), ("1", 0.5, 0, "A")), size=(2, 2))))
        texts = [board_findings.land_text(x) for x in board_findings.cut_lands(got)["numbered"]]
        self.assertEqual(len(texts), 2)
        for text in texts:
            self.assertNotIn("other copper", text)
            self.assertTrue(text.endswith("no track, via or zone fill of its net on it"), text)

    def test_pad_layers_are_the_boards_own(self):
        _, got = self.read("layers", kboard(knpth(4, "H1", 11, 15, 1)))
        self.assertEqual(got["footprints"][0]["pads"][0]["layers"], ["F.Cu", "B.Cu"])


if __name__ == "__main__":
    unittest.main()
