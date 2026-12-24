"""Tests for the acceptance gate (kailib.acceptance) and the paths that adopt board changes through it:
kai accept, optimize's automatic accept and edit --apply, plus the candidate paths reevaluate writes to.

Unit tests use synthetic board facts and DRC reports. The KiCad-backed tests (skipped without KiCad 10)
build synthetic boards and run kicad_ops and kicad-cli through core.run_cmd.
"""
import argparse
import copy
import io
import json
import re
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import acceptance, check_inputs, core, edit, history, report, routing  # noqa: E402
from kai import board as boardmod  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.board import board_facts  # noqa: E402
from kai.run import Run  # noqa: E402

KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()
DRC_OK = {"by_severity": {}, "by_type": {}, "unconnected_count": 0, "parity_count": 0}
EV_OK = {"drc": DRC_OK, "netclass_width_violations": 0}
OK_INTEGRITY = {"ok": True, "issues": []}


# --------------------------------------------------------------------------
# synthetic facts (the kicad_ops facts layout) and runs
# --------------------------------------------------------------------------

def seg(id_, net, start, end, layer="F.Cu", width=0.2, outside=0.0):
    return {"id": id_, "kind": "segment", "net": net, "layer": layer, "start": list(start), "end": list(end),
            "width": width, "length": 1.0, "locked": False, "outside_mm2": outside}


def arc(id_, net, start, mid, end, layer="F.Cu", width=0.2, outside=0.0):
    return dict(seg(id_, net, start, end, layer, width, outside), kind="arc", mid=list(mid))


def via(id_, net, pos, outside=0.0):
    return {"id": id_, "net": net, "pos": list(pos), "width": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"],
            "locked": False, "outside_mm2": outside}


def zone(id_, net, fills, keepout=False):
    """fills: {layer: (fill sha1, outside_mm2)}"""
    return {"id": id_, "net": net, "layers": sorted(fills), "priority": 0, "keepout": keepout, "name": "",
            "outline_sha1": "o1", "rules": None,
            "fill": {layer: {"sha1": s, "area_mm2": 10.0, "outside_mm2": o} for layer, (s, o) in fills.items()}}


def fp(id_, ref, pos=(10.0, 10.0), rot=0.0, pads=(("1", "A", "p1"), ("2", "B", "p2"))):
    return {"id": id_, "ref": ref, "fpid": "R:R_0402", "value": "10k", "layer": "F.Cu", "pos": list(pos), "rot": rot,
            "locked": False, "dnp": False,
            "pads": [{"id": pid, "number": n, "net": net, "pos": [pos[0] + i, pos[1]], "layers": ["F.Cu"],
                      "pinfunction": "", "pintype": "", "inside_outline": True}
                     for i, (n, net, pid) in enumerate(pads)]}


def facts(tracks=(), vias=(), zones=(), fps=(), outline=True, artwork=()):
    """artwork: (footprint id, artwork items) pairs"""
    return {"footprints": list(fps), "tracks": list(tracks), "vias": list(vias), "zones": list(zones),
            "nets": ["A", "B", "GND"], "has_board_outline": outline, "copper_layers": ["F.Cu", "B.Cu"],
            "artwork": [{"id": id_, "items": list(items)} for id_, items in artwork]}


class Captured(io.TextIOWrapper):
    """A stdout stand-in that, like the real one, has reconfigure() (core.print_json calls it)."""

    def __init__(self):
        super().__init__(io.BytesIO(), encoding="utf-8")

    def getvalue(self) -> str:
        self.flush()
        return self.buffer.getvalue().decode("utf-8")


def viol(type_, *uuids, severity="error"):
    return {"type": type_, "severity": severity, "description": type_,
            "items": [{"uuid": u, "description": f"item {u}", "pos": None} for u in uuids]}


def pviol(type_, *items, description="clearance 0.25 mm; actual 0.05 mm"):
    """A violation whose items are (uuid, x, y) as in the DRC JSON."""
    return {"type": type_, "severity": "error", "description": description,
            "items": [{"uuid": u, "description": f"item {u}", "pos": {"x": x, "y": y}} for u, x, y in items]}


def temp_run(case, files=None, meta=None) -> Path:
    """A run folder in a temp runs/ (RUNS patched: Run admits only its direct children)."""
    t = tempfile.TemporaryDirectory()
    case.addCleanup(t.cleanup)
    p = mock.patch.object(runmod, "RUNS", Path(t.name))
    p.start()
    case.addCleanup(p.stop)
    case.addCleanup(core.set_active_run, None)
    run = Path(t.name) / "20260101-000000-gate"
    for rel, text in (files or {}).items():
        (run / rel).parent.mkdir(parents=True, exist_ok=True)
        (run / rel).write_text(text, encoding="utf-8")
    (run / "reports").mkdir(parents=True, exist_ok=True)
    (run / "run.json").write_text(json.dumps({"project_rel_dir": "proj", "project_name": "p", "copied_dirs": ["proj"],
                                              "accepted": [], **(meta or {})}))
    return run


class GateStubs:
    """acceptance_gate with its KiCad steps replaced: board facts looked up by the board file's text, a fixed
    DRC summary, and strict-DRC violations per scratch tag ("work" / "candidate")."""

    def __init__(self, case, raised=("hole_clearance", "silk_over_copper")):
        self.facts, self.strict, self.cand_drc, self.raised = {}, {"work": [], "candidate": []}, DRC_OK, list(raised)
        self.excluded, self.unconnected = {}, []  # excluded: like strict
        self.not_raised, self.strict_runs = [], []  # (tag, checks raised on top of the tree's own ignored ones)
        look = lambda pcb, out: copy.deepcopy(self.facts[Path(pcb).read_text()])  # noqa: E731

        def strict(run, src, pcb, tag, out, **kw):
            self.strict_runs.append((tag, set(kw.get("raise_also", ()))))
            return {"kicad_version": "10.0.7", "raised": self.raised, "not_raised": self.not_raised,
                    "violations": self.strict.get(tag, []), "unconnected": self.unconnected,
                    "excluded": self.excluded.get(tag, []), "seconds": 0}
        stubs = {"baseline_record": lambda run: {"evaluation": EV_OK}, "board_facts": look,
                 "run_drc": lambda pcb, out, label: dict(self.cand_drc),
                 "refilled_board": lambda run, src, pcb, tag, out: pcb, "strict_drc": strict,
                 "restored_clearances": lambda run, pcb, restore, out, tag: pcb}
        for p in (mock.patch.multiple(acceptance, **stubs), mock.patch.object(edit, "board_facts", look)):
            p.start()
            case.addCleanup(p.stop)


# --------------------------------------------------------------------------
# what changed, and whether it stays on the board
# --------------------------------------------------------------------------

class ContainmentTest(unittest.TestCase):
    def check(self, base, cand):
        return acceptance.containment(cand, acceptance.copper_changes(base, cand))

    def test_new_copper_outside_is_found_with_its_area(self):
        cand = facts([seg("t1", "A", (1, 1), (5, 1)), seg("t2", "M0", (-2, 3), (5, 3), outside=0.4)],
                     [via("v1", "M0", (-1.85, 20), outside=0.28)])
        res = self.check(facts(), cand)
        self.assertEqual([(o["id"], o["outside_mm2"]) for o in res["outside"]], [("t2", 0.4), ("v1", 0.28)])
        self.assertEqual(res["checked"], 3)

    def test_unchanged_copper_is_not_the_candidates_even_with_a_new_kiid(self):
        old = seg("t1", "A", (-2, 3), (5, 3), outside=0.4)
        res = self.check(facts([old]), facts([dict(old, id="t1-reimported")]))
        self.assertEqual((res["outside"], res["checked"]), ([], 0))

    def test_changed_geometry_counts_with_the_same_kiid(self):
        res = self.check(facts([seg("t1", "A", (1, 3), (5, 3))]), facts([seg("t1", "A", (-2, 3), (5, 3), outside=0.4)]))
        self.assertEqual([o["id"] for o in res["outside"]], ["t1"])

    def test_copper_a_moved_outline_pushes_off_counts(self):
        res = self.check(facts([seg("t1", "A", (1, 3), (5, 3))]), facts([seg("t1", "A", (1, 3), (5, 3), outside=0.2)]))
        self.assertEqual([o["id"] for o in res["outside"]], ["t1"])

    def test_an_arc_is_judged_by_itself_not_by_its_chord(self):
        chord = seg("c1", "A", (1, 10), (1, 15))
        res = self.check(facts([chord]), facts([chord, arc("a1", "A", (1, 10), (-1.5, 12.5), (1, 15), outside=1.2)]))
        self.assertEqual([o["id"] for o in res["outside"]], ["a1"])

    def test_new_or_refilled_zone_fills_are_checked_unchanged_ones_not(self):
        before = zone("z1", "GND", {"F.Cu": ("f1", 0.0), "B.Cu": ("b1", 3.0)})  # B.Cu already sticks out
        after = zone("z1", "GND", {"F.Cu": ("f2", 16.0), "B.Cu": ("b1", 3.0)})
        res = self.check(facts(zones=[before]), facts(zones=[after, zone("z2", "B", {"B.Cu": ("n1", 0.5)})]))
        self.assertEqual([o["what"] for o in res["outside"]], ["zone fill GND on F.Cu", "zone fill B on B.Cu"])

    def test_keepouts_are_not_copper(self):
        ko = zone("k1", "", {"F.Cu": ("x", 9.0)}, keepout=True)
        self.assertEqual(self.check(facts(), facts(zones=[ko]))["outside"], [])

    def test_without_an_outline_new_copper_is_unverifiable(self):
        res = self.check(facts(), facts([seg("t1", "A", (1, 1), (2, 1), outside=None)], outline=False))
        self.assertEqual((res["outside"], res["unverifiable"]), ([], 1))

    def test_changed_ids_cover_tracks_vias_pads_and_zones(self):
        r2 = fp("f2", "R2", pos=(20, 10), pads=(("1", "A", "p3"),))
        base = facts([seg("t1", "A", (1, 1), (2, 1))], [via("v1", "A", (2, 1))],
                     [zone("z1", "GND", {"F.Cu": ("f1", 0.0)}), zone("z2", "B", {"B.Cu": ("g1", 0.0)})],
                     [fp("f1", "R1"), r2])
        cand = facts([seg("t1", "A", (1, 1), (2, 1)), seg("t2", "A", (2, 1), (3, 1))],
                     [via("v1", "A", (2, 1)), via("v2", "B", (3, 1))],
                     [zone("z1", "GND", {"F.Cu": ("f9", 0.0)}), zone("z2", "B", {"B.Cu": ("g1", 0.0)})],
                     [fp("f1", "R1", pos=(11, 10)), r2])
        self.assertEqual(acceptance.copper_changes(base, cand)["ids"], {"t2", "v2", "z1", "p1", "p2"})

    def test_pads_that_share_a_kiid_are_compared_one_by_one(self):
        def part(net, x=0):
            return fp("f1", "J1", pos=(10 + x, 10), pads=(("MP", net, "p"), ("MP", "A", "p")))
        base = facts(fps=[part("A")])
        self.assertEqual(acceptance.copper_changes(base, copy.deepcopy(base))["pads"], [])
        changed = acceptance.copper_changes(base, facts(fps=[part("B")]))  # the first: the last must not hide it
        self.assertEqual((changed["pads"], changed["ids"]), (["p"], {"p"}))
        moved = acceptance.copper_changes(base, facts(fps=[part("B", 5)]))
        self.assertEqual((moved["pads"], set(moved["moves"])), (["p"], {"f1"}))  # which pad only moved is not known

    def test_lost_arcs_by_net(self):
        a1, a2 = arc("a1", "A", (0, 0), (1, 1), (2, 0)), arc("a2", "B", (5, 0), (6, 1), (7, 0))
        cand = facts([a2, seg("x", "A", (0, 0), (2, 0)), dict(a1, id="kiid-churn", net="A", mid=[1, 1.5])])
        self.assertEqual(acceptance.lost_arcs(facts([a1, a2]), cand), {"A": 1})


class StrictFindingsTest(unittest.TestCase):
    RAISED = ["hole_clearance", "silk_over_copper", "track_not_centered_on_via", "pth_inside_courtyard"]

    def find(self, base, cand, changed):
        return acceptance.strict_findings({"raised": self.RAISED, "not_raised": [], "violations": base},
                                          {"raised": self.RAISED, "not_raised": [], "violations": cand}, set(changed))

    def test_hidden_violation_on_new_copper_blocks(self):
        r = self.find([], [viol("hole_clearance", "t-new", "npth")], {"t-new"})
        self.assertEqual([v["type"] for v in r["new_blocking"]], ["hole_clearance"])

    def test_old_copper_silkscreen_courtyards_and_known_violations_only_report(self):
        known = viol("hole_clearance", "t-old", "npth")
        r = self.find([known], [known, viol("hole_clearance", "t-old", "npth2"), viol("silk_over_copper", "s", "v-new"),
                                viol("pth_inside_courtyard", "p-moved", "fp")], {"v-new", "p-moved"})
        self.assertEqual(r["new_blocking"], [])
        self.assertEqual(r["new_by_type"], {"hole_clearance": 1, "pth_inside_courtyard": 1, "silk_over_copper": 1})

    def test_checks_the_project_keeps_on_are_left_to_the_normal_drc(self):
        r = self.find([], [viol("clearance", "t-new", "pad")], {"t-new"})
        self.assertEqual((r["new_blocking"], r["new_other"]), ([], []))

    def test_repeated_violations_are_counted(self):
        v = viol("track_not_centered_on_via", "t-old", "v-old")
        self.assertEqual(self.find([v], [v, v], set())["new_by_type"], {"track_not_centered_on_via": 1})

    # a violation the baseline has too stays old only while its items are unchanged or moved as one body

    TRACK = seg("t1", "A", (10, 13.35), (30, 13.35))

    @staticmethod
    def switches(pos1, pos2, rot1=0.0, rot2=0.0):
        """Two overlaid switch footprints: SW1 (an NPTH and a pin) and SW1B (an NPTH)."""
        return [fp("s1", "SW1", pos=pos1, rot=rot1, pads=(("", "", "s1h"), ("1", "A", "s1p"))),
                fp("s2", "SW1B", pos=pos2, rot=rot2, pads=(("", "", "s2h"),))]

    def judge(self, before, after, base, cand):
        ch = acceptance.copper_changes(before, after)
        return acceptance.strict_findings({"raised": self.RAISED + ["hole_to_hole", "courtyards_overlap"],
                                           "not_raised": [], "violations": base},
                                          {"raised": self.RAISED + ["hole_to_hole", "courtyards_overlap"],
                                           "not_raised": [], "violations": cand},
                                          ch["ids"], ch["moves"], set(ch["footprints"]))

    def test_an_npth_moved_into_a_track_it_already_came_too_close_to_is_new(self):
        hole = lambda y: fp("h1", "H1", pos=(20, y), pads=(("", "", "h1p"),))  # noqa: E731
        old = pviol("hole_clearance", ("t1", 10, 13.35), ("h1p", 20, 15),
                    description="Hole clearance violation (board setup constraints 0.25 mm; actual 0.05 mm)")
        new = pviol("hole_clearance", ("t1", 10, 13.35), ("h1p", 20, 14.4),
                    description="홀 공간거리 위반 (기판의 홀 제약조건 설정 공간거리 0.2500 mm; 실제값 0.0000 mm)")
        r = self.judge(facts([self.TRACK], fps=[hole(15)]), facts([self.TRACK], fps=[hole(14.4)]), [old], [new])
        self.assertEqual([v["type"] for v in r["new_blocking"]], ["hole_clearance"])
        unmoved = self.judge(facts([self.TRACK], fps=[hole(15)]), facts([self.TRACK], fps=[hole(15)]), [old],
                             [dict(old, description="홀 공간거리 위반 (실제값 0.0500 mm)")])  # localised text only
        self.assertEqual(unmoved["new_by_type"], {})

    def test_overlaid_switches_moved_or_turned_together_keep_their_old_violations(self):
        before = facts(fps=self.switches((10, 22), (11.5, 22)))
        olds = [pviol("hole_to_hole", ("s1h", 10, 22), ("s2h", 11.5, 22)),
                pviol("courtyards_overlap", ("s1", 10, 22), ("s2", 11.5, 22))]
        cases = {"moved": (self.switches((15, 24), (16.5, 24)), (15, 24), (16.5, 24)),
                 "turned": (self.switches((10, 22), (10, 20.5), 90, 90), (10, 22), (10, 20.5))}
        for name, (after, p1, p2) in cases.items():
            with self.subTest(name):
                news = [pviol("hole_to_hole", ("s1h", *p1), ("s2h", *p2), description="드릴홀이 서로 너무 가깝게 뚫음"),
                        pviol("courtyards_overlap", ("s1", *p1), ("s2", *p2))]
                r = self.judge(before, facts(fps=after), olds, news)
                self.assertEqual((r["new_blocking"], r["new_other"]), ([], []))

    def test_items_moved_apart_turned_differently_or_without_positions_are_new(self):
        before = facts(fps=self.switches((10, 22), (11.5, 22)))
        old = pviol("hole_to_hole", ("s1h", 10, 22), ("s2h", 11.5, 22))
        cases = {"apart": (self.switches((15, 24), (16.6, 24)), old, (15, 24), (16.6, 24)),
                 "turned one": (self.switches((15, 24), (16.5, 24), 0, 180), old, (15, 24), (16.5, 24)),
                 "no positions": (self.switches((15, 24), (16.5, 24)), viol("hole_to_hole", "s1h", "s2h"), None, None)}
        for name, (after, base_v, p1, p2) in cases.items():
            with self.subTest(name):
                new = (viol("hole_to_hole", "s1h", "s2h") if p1 is None
                       else pviol("hole_to_hole", ("s1h", *p1), ("s2h", *p2)))
                r = self.judge(before, facts(fps=after), [base_v], [new])
                self.assertEqual([v["type"] for v in r["new_blocking"]], ["hole_to_hole"])

    def test_an_item_swung_around_another_at_the_same_distance_is_new(self):
        hole = lambda x, y: fp("h1", "H1", pos=(x, y), pads=(("", "", "h1p"),))  # noqa: E731
        moved = seg("t1", "A", (10, 14.35), (30, 14.35))  # the track moved (0, +1)
        old = pviol("hole_clearance", ("t1", 10, 13.35), ("h1p", 20, 15))
        # H1 lands 10.135 mm from the track start, as before, but not where the track's move puts it
        swung = self.judge(facts([self.TRACK], fps=[hole(20, 15)]), facts([moved], fps=[hole(11.65, 24.35)]), [old],
                           [pviol("hole_clearance", ("t1", 10, 14.35), ("h1p", 11.65, 24.35))])
        self.assertEqual([v["type"] for v in swung["new_blocking"]], ["hole_clearance"])
        together = self.judge(facts([self.TRACK], fps=[hole(20, 15)]), facts([moved], fps=[hole(20, 16)]), [old],
                              [pviol("hole_clearance", ("t1", 10, 14.35), ("h1p", 20, 16))])
        self.assertEqual(together["new_by_type"], {})

    def test_switches_flipped_together_keep_their_old_violation(self):
        before = facts(fps=self.switches((10, 22), (11.5, 22)))
        old = pviol("hole_to_hole", ("s1h", 10, 22), ("s2h", 11.5, 22))
        cases = {"flipped left-right about x 12": ((14, 22), (12.5, 22), {}),
                 "flipped, not mirrored": ((14, 22), (15.5, 22), {"hole_to_hole": 1})}
        for name, (p1, p2, expected) in cases.items():
            with self.subTest(name):
                after = facts(fps=self.switches(p1, p2, 180, 180))
                for f in after["footprints"]:
                    f["layer"] = "B.Cu"
                r = self.judge(before, after, [old], [pviol("hole_to_hole", ("s1h", *p1), ("s2h", *p2))])
                self.assertEqual(r["new_by_type"], expected)

    def test_a_drill_enlarged_in_place_is_a_change_not_a_move(self):
        def hole(drill):
            h = fp("h1", "H1", pos=(20, 15), pads=(("", "", "h1p"),))
            h["pads"][0].update(type="np_thru_hole", shape="circle", size=[drill, drill], drill=[drill, drill],
                                drill_shape="circle", angle=0.0, geometry=f"g{drill}")
            return h
        before, after = facts([self.TRACK], fps=[hole(3.0)]), facts([self.TRACK], fps=[hole(3.4)])
        ch = acceptance.copper_changes(before, after)
        self.assertEqual((ch["pads"], ch["footprints"], ch["moves"]), (["h1p"], ["h1"], {}))
        old = pviol("hole_clearance", ("t1", 10, 13.35), ("h1p", 20, 15))
        r = self.judge(before, after, [old], [dict(old, description="홀 공간거리 위반 (실제값 0.0000 mm)")])
        self.assertEqual([v["type"] for v in r["new_blocking"]], ["hole_clearance"])


class StrictReviewTest(unittest.TestCase):
    """Every strict violation is new, a known one to recheck, a known unchanged one or resolved; the lists the gate
    blocks on and counts stay what they were."""
    TRACK = seg("t1", "A", (10, 13.35), (30, 13.35))
    CHECKS = ["hole_clearance", "courtyards_overlap", "lib_footprint_mismatch", "silk_overlap"]

    @staticmethod
    def hole(y=15, drill=3.0):
        h = fp("h1", "H1", pos=(20, y), pads=(("", "", "h1p"),))
        h["pads"][0].update(size=[drill, drill], drill=[drill, drill], geometry=f"g{drill}")
        return h

    @staticmethod
    def close(actual, y=15, limit=0.25, ids=("t1", "h1p")):
        """The track beside the hole, measured `actual`, as KiCad words it in some language."""
        return pviol("hole_clearance", (ids[0], 10, 13.35), (ids[1], 20, y),
                     description=f"홀 공간거리 위반 (설정 공간거리 {limit:.4f} mm; 실제값 {actual:.4f} mm)")

    def review(self, before, after, base, cand, excluded=((), ())):
        ch = acceptance.copper_changes(before, after)
        plain = acceptance.copper_changes({**before, "artwork": []}, {**after, "artwork": []})
        self.assertEqual({**ch, "artwork": {}}, plain)  # artwork is in no list that decides something
        found = acceptance.strict_findings(
            {"raised": self.CHECKS, "not_raised": [], "violations": base, "excluded": list(excluded[0])},
            {"raised": self.CHECKS, "not_raised": [], "violations": cand, "excluded": list(excluded[1])},
            ch["ids"], ch["moves"], set(ch["footprints"]), ch["how"], ch["artwork"])
        counts = found["breakdown"]["by_type"]
        self.assertEqual(sum(sum(counts[k].values()) for k in ("new", "recheck", "unchanged")), len(cand))
        return found, counts

    def test_a_paste_only_edit_leaves_a_known_courtyard_overlap_to_recheck(self):
        def board(corner):
            part = fp("f1", "U1", pads=(("1", "A", "p1"), ("", "", "paste")))
            part["pads"][1].update(layers=[], size=[0.5, 0.5], shape=corner)
            return facts(fps=[part, fp("f2", "ANT1", pos=(12, 10), pads=())])
        known = pviol("courtyards_overlap", ("f1", 10, 10), ("f2", 12, 10), description="Courtyards overlap")
        found, counts = self.review(board("rect"), board("roundrect"), [known], [known])
        self.assertEqual((found["new_by_type"], counts["new"]), ({"courtyards_overlap": 1}, {}))
        row, = found["breakdown"]["recheck"]
        self.assertEqual((row["check"], [i["uuid"] for i in row["items"]], row["changed"], row["effect"]),
                         ("courtyards_overlap", ["f1", "f2"], {"f1": ["paste/mask only"]}, "uncertain"))
        self.assertNotIn("measured_mm", row)

    PASTE, SILK = "paste pad a1 line 0,0", "s1 F.SilkS b1 line 0,0 5000,0"

    def drawn(self, *items, x=10, drill=3.0, **kw):
        """U1 beside H1, with the artwork `items`."""
        part = fp("f1", "U1", pos=(x, 10), pads=(("1", "A", "p1"), ("", "", "paste")))
        part["pads"][1].update(layers=[], size=[0.5, 0.5])
        return facts(fps=[part, self.hole(drill=drill)], artwork=[("f1", items), ("h1", [])], **kw)

    def test_edits_of_artwork_alone_leave_known_findings_of_the_part_to_recheck(self):
        known = pviol("courtyards_overlap", ("f1", 10, 10), ("h1", 20, 15), description="Courtyards overlap")
        cases = {"paste corner": (("paste pad a2 line 0,0", self.SILK), ["paste/mask only"]),
                 "silkscreen": ((self.PASTE, "s1 F.SilkS b1 line 0,0 6000,0"), ["silkscreen"]),
                 "line width": ((self.PASTE, "s1 F.SilkS b2 line 0,0 5000,0"), ["silkscreen"]),
                 "a line less": ((self.PASTE,), ["silkscreen"]),
                 "courtyard": ((self.PASTE, self.SILK, "c1 F.CrtYd c1 ring 0,0 9,0 9,9"), ["courtyard"]),
                 "fabrication and a copper drawing": (
                     (self.PASTE, self.SILK, "x1 F.Fab c1 line 0,0", "x2 F.Cu c1 line 0,0"),
                     ["fabrication", "other graphics"]),
                 "nothing": ((self.SILK, self.PASTE), None)}
        for name, (items, changed) in cases.items():
            with self.subTest(name):
                before, after = self.drawn(self.PASTE, self.SILK), self.drawn(*items)
                found, counts = self.review(before, after, [known], [known])
                self.assertEqual((found["new_blocking"], found["new_other"], found["new_by_type"]), ([], [], {}))
                if changed is None:
                    self.assertEqual(counts["unchanged"], {"courtyards_overlap": 1})
                    continue
                row, = found["breakdown"]["recheck"]
                self.assertEqual((row["changed"], row["effect"]), ({"f1": changed}, "uncertain"))

    def test_the_drawing_a_finding_names_is_told_apart_from_the_others_of_its_part(self):
        silk = [pviol("silk_overlap", (uid, 10, 10), ("text", 12, 10), description="(0.1 mm; actual 0.05 mm)")
                for uid in ("s1", "s2")]
        other = "s2 F.SilkS b1 line 0,9 5,9"
        found, counts = self.review(self.drawn(self.SILK, other), self.drawn("s1 F.SilkS b9 line 0,0 5000,0", other),
                                    silk, silk)
        self.assertEqual((counts["recheck"], counts["unchanged"]), ({"silk_overlap": 1}, {"silk_overlap": 1}))
        self.assertEqual(found["breakdown"]["recheck"][0]["changed"], {"s1": ["silkscreen"]})
        shifted = pviol("silk_overlap", ("s1", 10, 11), ("text", 12, 10), description="(0.1 mm; actual 0.05 mm)")
        found, _ = self.review(self.drawn(self.SILK), self.drawn("s1 F.SilkS b1 line 0,1000 5000,1000"), silk[:1],
                               [shifted])
        self.assertEqual(found["breakdown"]["recheck"][0]["changed"], {"s1": ["moved", "silkscreen"]})

    def test_artwork_counts_beside_the_other_changes_of_an_item(self):
        known = pviol("courtyards_overlap", ("f1", 10, 10), ("h1", 20, 15), description="Courtyards overlap")
        redrawn = "s1 F.SilkS b2 line 0,0 5000,0"
        found, _ = self.review(self.drawn(self.PASTE, self.SILK), self.drawn(self.PASTE, redrawn, x=11), [known],
                               [pviol("courtyards_overlap", ("f1", 11, 10), ("h1", 20, 15),
                                      description="Courtyards overlap")])
        self.assertEqual(found["breakdown"]["recheck"][0]["changed"], {"f1": ["moved", "silkscreen"]})
        smaller = self.drawn("paste pad a2 line 0,0", redrawn)
        smaller["footprints"][0]["pads"][1]["size"] = [0.4, 0.4]
        found, _ = self.review(self.drawn(self.PASTE, self.SILK), smaller, [known], [known])
        self.assertEqual(found["breakdown"]["recheck"][0]["changed"], {"f1": ["paste/mask", "silkscreen"]})

    def test_a_part_moved_with_its_neighbour_but_redrawn_is_rechecked(self):
        def board(x, silk):
            return facts(fps=[fp("s1", "SW1", pos=(x, 22), pads=()), fp("s2", "SW2", pos=(x + 1.5, 22), pads=())],
                         artwork=[("s1", [silk]), ("s2", [])])

        def v(x):
            return pviol("courtyards_overlap", ("s1", x, 22), ("s2", x + 1.5, 22), description="Courtyards overlap")
        for silk, expected in ((self.SILK, "unchanged"), ("s1l F.SilkS b2 line 0,0", "recheck")):
            with self.subTest(expected):
                found, counts = self.review(board(10, self.SILK), board(15, silk), [v(10)], [v(15)])
                self.assertEqual((found["new_by_type"], counts[expected]), ({}, {"courtyards_overlap": 1}))

    def test_facts_without_artwork_leave_every_known_finding_uncertain(self):
        known = [viol("courtyards_overlap", "f1", "h1"), viol("silk_overlap", "s1", "text")]
        board, old = self.drawn(self.PASTE, self.SILK), self.drawn()
        del old["artwork"]  # as an earlier kicad_ops wrote them
        for before, after in ((old, board), (board, old), (old, old)):
            ch = acceptance.copper_changes(before, after)
            self.assertIsNone(ch["artwork"])
            strict = {"raised": self.CHECKS, "not_raised": [], "violations": known}
            found = acceptance.strict_findings(strict, strict, ch["ids"], ch["moves"], set(ch["footprints"]),
                                               ch["how"], ch["artwork"])
            self.assertEqual((found["new_by_type"], found["breakdown"]["by_type"]["unchanged"]), ({}, {}))
            self.assertEqual({r["check"]: (r["changed"], r["effect"]) for r in found["breakdown"]["recheck"]},
                             {"courtyards_overlap": ({"f1": ["unknown"], "h1": ["unknown"]}, "uncertain"),
                              "silk_overlap": ({"s1": ["unknown"], "text": ["unknown"]}, "uncertain")})

    def test_the_reasons_of_a_strict_edit_do_not_change_with_the_artwork(self):
        def result(*violations):
            return {"violations": list(violations), "unconnected": [], "parity": [], "excluded": [], "parity_excluded": []}

        def judge(before, after):
            return acceptance.manual_strict_findings({}, {}, result(known, self.close(0.05)), result(known, self.close(0)),
                                                     acceptance.copper_changes(before, after), after)
        known = viol("courtyards_overlap", "f1", "h1")
        board = facts([self.TRACK], fps=[fp("f1", "U1"), self.hole()], artwork=[("f1", [self.PASTE])])
        after = facts([self.TRACK], fps=[fp("f1", "U1"), self.hole(drill=3.1)], artwork=[("f1", [])])
        plain, redrawn = judge(board, {**after, "artwork": board["artwork"]}), judge(board, after)
        self.assertEqual(sorted((r["violation"]["type"], r["status"]) for r in redrawn["reasons"]),
                         [("courtyards_overlap", "recheck"), ("hole_clearance", "recheck")])
        self.assertEqual((redrawn["reasons"], redrawn["allowed_open"]), (plain["reasons"], plain["allowed_open"]))
        one = judge(board, {**board, "artwork": after["artwork"]})
        self.assertEqual((one["reasons"], one["breakdown"]["strict"]["recheck"]), ([], 2))

    def test_a_moved_hole_too_close_to_the_same_track(self):
        found, counts = self.review(facts([self.TRACK], fps=[self.hole()]), facts([self.TRACK], fps=[self.hole(14.4)]),
                                    [self.close(0.05)], [self.close(0, 14.4)])
        self.assertEqual([v["type"] for v in found["new_blocking"]], ["hole_clearance"])
        self.assertEqual((counts["new"], counts["recheck"]), ({}, {"hole_clearance": 1}))
        row, = found["breakdown"]["recheck"]
        self.assertEqual((row["changed"], row["measured_mm"], row["effect"]), ({"h1p": ["moved"]}, [0.05, 0.0], "worse"))

    def test_the_measured_value_says_worse_better_or_equal(self):
        before, after = facts([self.TRACK], fps=[self.hole()]), facts([self.TRACK], fps=[self.hole(drill=3.1)])
        cases = [((0.2,), (0.1,), "worse"), ((0.1,), (0.2,), "better"), ((0.1,), (0.1001,), "equal"),
                 ((0.0,), (0.0,), "uncertain"),  # touching before and after: KiCad does not say how deep
                 ((0.1, 0.25), (0.1, 0.3), "uncertain")]  # another limit
        for old, new, effect in cases:
            with self.subTest(old=old, new=new):
                def v(actual, limit=0.25):
                    return self.close(actual, limit=limit)
                found, _ = self.review(before, after, [v(*old)], [v(*new)])
                row, = found["breakdown"]["recheck"]
                self.assertEqual((row["effect"], row["changed"]), (effect, {"h1p": ["resized"]}))
                self.assertEqual(found["new_by_type"], {"hole_clearance": 1})
        self.assertEqual(row["limit_mm"], [0.25, 0.3])

    def test_the_decimals_of_another_language_measure_the_same(self):
        def v(actual, point, limit="1.2000"):
            text = f"Loch-Freiraum-Verstoß (Freiraum {limit} mm; tatsächlich {actual:.4f} mm)".replace(".", point)
            return pviol("hole_clearance", ("t1", 10, 13.35), ("h1p", 20, 15), description=text)
        before, after = facts([self.TRACK], fps=[self.hole()]), facts([self.TRACK], fps=[self.hole(14.4)])
        for point in ".,/":  # English, German and Persian KiCad
            with self.subTest(point):
                found, _ = self.review(before, after, [v(1.05, point)], [v(0.25, point)])
                row, = found["breakdown"]["recheck"]
                self.assertEqual((row["measured_mm"], row["effect"]), ([1.05, 0.25], "worse"))
                _, counts = self.review(before, before, [v(1.05, point)], [v(1.0501, point)])
                self.assertEqual(counts["unchanged"], {"hole_clearance": 1})
                _, counts = self.review(before, before, [v(1.05, point)], [v(1.06, point)])
                self.assertEqual(counts["recheck"], {"hole_clearance": 1})

    def test_a_pad_with_another_number_clearance_or_layer_leaves_a_library_mismatch_to_recheck(self):
        def board(side="F.Cu", **pad):
            part = {**fp("f1", "R1"), "layer": side}
            part["pads"][0].update({"layers": [side], **pad})
            return facts(fps=[part])
        known = viol("lib_footprint_mismatch", "f1")
        for change in ({"number": "7"}, {"clearance": 0.5}, {"layers": ["B.Cu"]}):
            with self.subTest(change):
                found, counts = self.review(board(), board(**change), [known], [known])
                self.assertEqual((found["new_by_type"], counts["recheck"]), ({}, {"lib_footprint_mismatch": 1}))
                self.assertEqual(found["breakdown"]["recheck"][0]["changed"], {"f1": ["pads"]})
        _, counts = self.review(board(), board(net="B"), [known], [known])  # no library states a net
        self.assertEqual(counts["unchanged"], {"lib_footprint_mismatch": 1})
        found, _ = self.review(board(), board(side="B.Cu"), [known], [known])
        self.assertEqual(found["breakdown"]["recheck"][0]["changed"], {"f1": ["flipped"]})

    def test_other_attributes_leave_every_known_finding_of_the_part_to_recheck(self):
        def board(**change):
            return facts(fps=[{**fp("f1", "R1"), "attributes": ["smd"], **change}, fp("f2", "R2")])
        known = [viol("lib_footprint_mismatch", "f1"), viol("lib_footprint_mismatch", "f2")]
        found, counts = self.review(board(), board(attributes=["exclude_from_bom", "smd"]), known, known)
        self.assertEqual((found["new_by_type"], counts["unchanged"]), ({}, {"lib_footprint_mismatch": 1}))
        self.assertEqual([r["changed"] for r in found["breakdown"]["recheck"]], [{"f1": ["attributes"]}])

    def test_copies_that_share_a_kiid_are_touched_only_when_one_of_them_changed(self):
        def board(x=1, order=1):
            return facts(fps=[{**f, "pads": f["pads"][::order]} for f in (fp("f", "R1", (x, 1)), fp("f", "R2", (9, 9)))])
        known = [viol("lib_footprint_mismatch", "f"),
                 pviol("courtyards_overlap", ("f", 1, 1), ("f", 9, 9), description="Courtyards overlap")]
        types = {"courtyards_overlap": 1, "lib_footprint_mismatch": 1}
        for after in (board(), board(order=-1)):  # KiCad sorts the pads when it saves the board
            found, counts = self.review(board(), after, known, known)
            self.assertEqual((found["new_by_type"], counts["unchanged"], counts["recheck"]), (types, types, {}))
        found, counts = self.review(board(), board(2), known, known)
        self.assertEqual((found["new_by_type"], counts["recheck"]), (types, types))
        self.assertEqual({str(r["changed"]) for r in found["breakdown"]["recheck"]}, {"{'f': ['unknown']}"})

    def test_a_new_library_mismatch_is_new_and_a_known_one_of_a_moved_part_is_not(self):
        def board(x):
            return facts(fps=[fp("f1", "R1", pos=(x, 10)), fp("f2", "R2", pos=(30, 10))])
        known, new = viol("lib_footprint_mismatch", "f1"), viol("lib_footprint_mismatch", "f2")
        found, counts = self.review(board(10), board(11), [known], [known, new])
        self.assertEqual((found["new_by_type"], counts["new"], counts["recheck"]),
                         ({"lib_footprint_mismatch": 2}, {"lib_footprint_mismatch": 1}, {"lib_footprint_mismatch": 1}))
        self.assertEqual([i["uuid"] for r in found["breakdown"]["new"] for i in r["items"]], ["f2"])

    def test_an_unresolved_identity_is_never_called_unchanged(self):
        board = facts([self.TRACK], fps=[self.hole()])
        for name, uid in (("missing", None), ("nil", acceptance._NIL_UUID)):
            with self.subTest(name):
                known = self.close(0.05, ids=("t1", uid))
                found, counts = self.review(board, board, [known], [known])
                self.assertEqual((found["new_by_type"], counts["unchanged"]), ({}, {}))  # the gate counts as before
                row, = found["breakdown"]["recheck"]
                self.assertEqual((row["identity"], row["effect"], row["changed"]), ("unresolved", "uncertain", {}))

    def test_resolved_unchanged_and_excluded_findings(self):
        board = facts([self.TRACK], fps=[self.hole()])
        kept, gone, hidden = self.close(0.05), viol("silk_overlap", "s1", "s2"), viol("silk_overlap", "s3", "s4")
        found, counts = self.review(board, board, [kept, gone, hidden], [kept], ((), [hidden]))
        self.assertEqual(counts, {"new": {}, "recheck": {}, "unchanged": {"hole_clearance": 1},
                                  "resolved": {"silk_overlap": 1}})  # an exclusion resolves nothing
        self.assertEqual([i["uuid"] for i in found["breakdown"]["resolved"][0]["items"]], ["s1", "s2"])
        found, counts = self.review(board, board, [], [hidden], ([hidden], ()))
        self.assertEqual((found["new_by_type"], counts["new"]), ({"silk_overlap": 1}, {}))
        self.assertTrue(found["breakdown"]["recheck"][0]["excluded_before"])

    def test_items_moved_as_one_body_are_unchanged_only_with_the_same_number(self):
        def board(x):
            return facts(fps=[fp("s1", "SW1", pos=(x, 22), pads=(("", "", "a"),)),
                              fp("s2", "SW2", pos=(x + 1.5, 22), pads=(("", "", "b"),))])

        def v(x, actual):
            return pviol("hole_clearance", ("a", x, 22), ("b", x + 1.5, 22), description=f"(0.25 mm; actual {actual} mm)")
        for actual, expected in (("0.05", "unchanged"), ("0.02", "recheck")):
            with self.subTest(actual):
                found, counts = self.review(board(10), board(15), [v(10, "0.05")], [v(15, actual)])
                self.assertEqual((found["new_by_type"], counts[expected]), ({}, {"hole_clearance": 1}))

    def test_items_moved_as_one_body_are_rechecked_when_they_changed_otherwise_too(self):
        def board(x, **change):
            first = fp("s1", "SW1", pos=(x, 22), pads=(("", "", "a"),))
            first["pads"][0].update(change.pop("pad", {}))
            return facts(fps=[{**first, **change}, fp("s2", "SW2", pos=(x + 1.5, 22), pads=())])

        def v(x):
            return pviol("courtyards_overlap", ("s1", x, 22), ("s2", x + 1.5, 22), description="Courtyards overlap")
        for change, kind in (({}, None), ({"attributes": ["dnp"]}, "attributes"), ({"clearance": 0.3}, "settings"),
                             ({"pad": {"clearance": 0.3}}, "pads")):
            with self.subTest(change):
                found, counts = self.review(board(10), board(15, **change), [v(10)], [v(15)])
                self.assertEqual((found["new_by_type"], counts["unchanged"]),  # the gate counts it as before
                                 ({}, {} if kind else {"courtyards_overlap": 1}))
                self.assertEqual([sorted(r["changed"]["s1"]) for r in found["breakdown"]["recheck"]],
                                 [sorted(["moved", kind])] if kind else [])

    def test_a_known_item_kicad_measures_differently_is_rechecked_though_the_facts_saw_no_change(self):
        board = facts([self.TRACK], fps=[self.hole()])
        found, counts = self.review(board, board, [self.close(0.2)], [self.close(0.1)])
        self.assertEqual((found["new_by_type"], counts["recheck"]), ({}, {"hole_clearance": 1}))
        self.assertEqual((found["breakdown"]["recheck"][0]["changed"], found["breakdown"]["recheck"][0]["effect"]),
                         ({}, "worse"))
        text = pviol("silk_overlap", ("s1", 1, 1), ("s2", 2, 2), description="Silkscreen clearance")
        moved = pviol("silk_overlap", ("s1", 1, 1.5), ("s2", 2, 2), description="Silkscreen clearance")
        found, _ = self.review(board, board, [text], [moved])  # the facts hold no silkscreen: the DRC positions do
        self.assertEqual(found["breakdown"]["recheck"][0]["changed"], {"s1": ["moved"]})

    def test_repeated_violations_of_the_same_items_pair_by_their_number_or_stay_uncertain(self):
        before, after = facts([self.TRACK], fps=[self.hole()]), facts([self.TRACK], fps=[self.hole(drill=3.1)])
        found, counts = self.review(before, before, [self.close(0.1), self.close(0.2)], [self.close(0.2)])
        self.assertEqual((counts["unchanged"], counts["resolved"]), ({"hole_clearance": 1}, {"hole_clearance": 1}))
        self.assertIn("0.1000", found["breakdown"]["resolved"][0]["description"])
        found, counts = self.review(before, after, [self.close(0.1), self.close(0.2)], [self.close(0.05), self.close(0.2)])
        self.assertEqual(sorted((r["effect"], r["measured_mm"][1]) for r in found["breakdown"]["recheck"]),
                         [("uncertain", 0.05), ("uncertain", 0.2)])

    def test_how_each_item_changed(self):
        def part(pos=(10, 10), rot=0.0, side="F.Cu", net="A", size=1.0, **kw):
            f = fp("f1", "R1", pos=pos, rot=rot, pads=(("1", net, "p1"),))
            f["layer"] = side
            f["pads"][0].update(size=[size, size], geometry=f"g{size}", **kw)
            return f
        z, filled = zone("z1", "GND", {"F.Cu": ("a", 0.0)}), zone("z1", "GND", {"F.Cu": ("b", 0.0)})
        cases = {"moved": ({"fps": [part((11, 10))]}, {"f1": ["moved"], "p1": ["moved"]}),
                 "flipped": ({"fps": [part(side="B.Cu", layers=["B.Cu"])]}, {"f1": ["flipped"], "p1": ["flipped"]}),
                 "turned": ({"fps": [part(rot=90.0)]}, {"f1": ["turned"], "p1": ["turned"]}),
                 "resized": ({"fps": [part(size=2.0)]}, {"f1": ["pads"], "p1": ["resized"]}),
                 "net": ({"fps": [part(net="B")]}, {"p1": ["net"]}),
                 "own clearance": ({"fps": [part(clearance=0.1)]}, {"f1": ["pads"], "p1": ["settings"]}),
                 "another item": ({"vias": [via("v1", "A", (1, 1)), via("v2", "A", (2, 2))]}, {"v2": ["unknown"]}),
                 "track moved": ({"tracks": [seg("t1", "A", (0, 1), (5, 1))]}, {"t1": ["moved"]}),
                 "track end": ({"tracks": [seg("t1", "A", (0, 0), (6, 0))]}, {"t1": ["reshaped"]}),
                 "track net and width": ({"tracks": [seg("t1", "B", (0, 0), (5, 0), width=0.3)]}, {"t1": ["net", "resized"]}),
                 "refilled": ({"zones": [filled]}, {"z1": ["refilled"]}),
                 "zone outline": ({"zones": [{**z, "outline_sha1": "o2", "priority": 1}]}, {"z1": ["reshaped", "settings"]}),
                 "one KIID twice": ({"vias": [via("v1", "A", (1, 1)), via("v1", "A", (2, 2))]}, {"v1": ["unknown"]})}
        base = {"tracks": [seg("t1", "A", (0, 0), (5, 0))], "vias": [via("v1", "A", (1, 1))], "zones": [z], "fps": [part()]}
        self.assertEqual(acceptance.copper_changes(facts(**base), facts(**base))["how"], {})
        for name, (change, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(acceptance.copper_changes(facts(**base), facts(**{**base, **change}))["how"], expected)


class ExcludedChangesTest(unittest.TestCase):
    """Which excluded violations are still the ones the exclusion was given for."""
    HOLE, PAD = (("", "", "h1"),), (("1", "GND", "p1"),)

    def find(self, old, new, before=None, after=None):
        before = before or facts(fps=[fp("f1", "H1", (10, 10), pads=self.HOLE), fp("f2", "R1", (12, 10), pads=self.PAD)],
                                 zones=[zone("z1", "GND", {"F.Cu": ("a", 0.0)})])
        after = after or before
        found = acceptance.excluded_changes({"excluded": old}, {"excluded": new}, before, after,
                                            acceptance.copper_changes(before, after))
        return [e["text"].split(":")[0] for e in found]

    @staticmethod
    def pair(x1=10, x2=12, actual="0.2000", type_="hole_clearance", ids=("h1", "p1"), y=10):
        return pviol(type_, (ids[0], x1, y), (ids[1], x2, y),
                     description=f"공간거리 위반 (설정 0.2500 mm; 실제 값 {actual} mm)")

    @staticmethod
    def board(x1, x2, fill="a", **kw):
        return facts(fps=[fp("f1", "H1", (x1, 10), pads=ExcludedChangesTest.HOLE),
                          fp("f2", "R1", (x2, 10), pads=ExcludedChangesTest.PAD)],
                     zones=[dict(zone("z1", "GND", {"F.Cu": (fill, 0.0)}), **kw)])

    def test_unchanged_and_rigidly_moved_items(self):
        self.assertEqual(self.find([self.pair()], [self.pair()]), [])
        self.assertEqual(self.find([self.pair()], [self.pair(20, 22, "0.1999")], self.board(10, 12), self.board(20, 22)),
                         [])
        self.assertEqual(self.find([self.pair(), self.pair(actual="0.1000")],
                                   [self.pair(actual="0.1000"), self.pair()]), [])

    def test_items_moved_apart_resized_or_new(self):
        changed, new = ["excluded violation whose items or numbers changed"], [
            "excluded violation the current board does not have excluded"]
        self.assertEqual(self.find([self.pair()], [self.pair(10, 11, "0.0000")], self.board(10, 12), self.board(10, 11)),
                         changed)
        resized = self.board(10, 12)
        resized["footprints"][1]["pads"][0]["geometry"] = "larger"
        self.assertEqual(self.find([self.pair()], [self.pair()], self.board(10, 12), resized), changed)
        self.assertEqual(self.find([], [self.pair()]), new)
        for decimal, found in ((".", []), (",", changed)):  # never fewer questions than before kai read 0,2000
            numbers = [n.replace(".", decimal) for n in ("0.2000", "0.2001")]
            self.assertEqual(self.find([self.pair(actual=numbers[0])], [self.pair(actual=numbers[1])]), found)
        self.assertEqual(self.find([self.pair()], [self.pair(), self.pair()]), new)
        self.assertEqual(self.find([viol("hole_clearance", "h1", "p1")], [viol("hole_clearance", "h1", "p1")]), changed)

    def test_an_item_the_facts_do_not_know_is_judged_by_position_and_measured_number(self):
        edge = lambda x, actual: self.pair(10, x, actual, "copper_edge_clearance", ("p1", "edge"))  # noqa: E731
        changed = ["excluded violation whose items or numbers changed"]
        self.assertEqual(self.find([edge(12, "0.2000")], [edge(12, "0.2000")]), [])
        self.assertEqual(self.find([edge(12, "0.2000")], [edge(11.9, "0.1000")]), changed)
        self.assertEqual(self.find([edge(12, "0.2000")], [edge(12, "0.1000")]), changed)  # only its other end moved
        silk = lambda x, y=10: self.pair(x, x, "0", "silk_over_copper", ("p1", "text"), y)  # noqa: E731
        self.assertEqual(self.find([silk(12)], [silk(22)], self.board(10, 12), self.board(10, 22)), [])  # its own text

    def test_a_refilled_zone_is_in_place_a_redrawn_one_changed(self):
        thermal = lambda n: self.pair(10, 12, n, "starved_thermal", ("z1", "p1"))  # noqa: E731
        base, refilled = self.board(10, 12), self.board(10, 12, fill="b")
        self.assertEqual(self.find([thermal("1")], [thermal("1")], base, refilled), [])
        self.assertEqual(len(self.find([thermal("1")], [thermal("0")], base, refilled)), 1)
        self.assertEqual(len(self.find([thermal("1")], [thermal("1")], base, self.board(10, 12, outline_sha1="o2"))), 1)


class StrictDrcCopyTest(unittest.TestCase):
    def test_scratch_copy_raises_ignored_checks_and_leaves_the_project_alone(self):
        pro = {"board": {"design_settings": {"rule_severities": {"hole_clearance": "ignore", "clearance": "error",
                                                                 "silk_overlap": "warning"}}}}
        run_dir = temp_run(self, {"work/proj/p.kicad_pro": json.dumps(pro), "work/proj/p.kicad_pcb": "work-board",
                                  "work/proj/p.kicad_dru": "(version 1)", "work/proj/datasheets/d.pdf": "pdf",
                                  "candidates/001-x/project/proj/p.kicad_pcb": "cand-board"})
        run, seen = Run(run_dir), {}

        raw_out = run_dir / "reports" / "gate" / "strict-drc-candidate.raw.json"

        def tree():
            return {p: p.read_bytes() for p in run_dir.rglob("*")
                    if p.is_file() and "scratch" not in p.parts and p != raw_out}
        before = tree()

        def fake_run_cmd(cmd, **kw):
            pcb, raw = Path(cmd[-1]), Path(cmd[cmd.index("--output") + 1])
            seen.update(pcb=pcb, board=pcb.read_text(), dru=pcb.with_suffix(".kicad_dru").read_text(),
                        pro=json.loads(pcb.with_suffix(".kicad_pro").read_text()),
                        datasheets=(pcb.parent / "datasheets").exists(), cmd=[str(c) for c in cmd])
            raw.write_text(json.dumps({"ignored_checks": [{"key": "silk_overlap"}], "violations": [
                viol("hole_clearance", "t1", "h1"), dict(viol("silk_overlap", "s1", "s2"), excluded=True)]}))
            return 0, "", "", 0.1

        with mock.patch.object(acceptance, "run_cmd", fake_run_cmd):
            res = acceptance.strict_drc(run, run.tree("work"), run_dir / "candidates/001-x/project/proj/p.kicad_pcb",
                                        "candidate", run_dir / "reports" / "gate")
        self.assertEqual(seen["pcb"], run_dir / "scratch/strict-drc/candidate/proj/p.kicad_pcb")
        self.assertEqual((seen["board"], seen["dru"], seen["datasheets"]), ("cand-board", "(version 1)", False))
        sev = seen["pro"]["board"]["design_settings"]["rule_severities"]
        self.assertEqual((sev["hole_clearance"], sev["clearance"], sev["silk_overlap"]), ("error", "error", "warning"))
        self.assertEqual(sev["track_not_centered_on_via"], "error")  # absent from the file; KiCad 10 ignores it
        self.assertIn("hole_clearance", res["raised"])
        self.assertNotIn("clearance", res["raised"])
        self.assertEqual([v["type"] for v in res["violations"]], ["hole_clearance"])
        self.assertEqual([v["type"] for v in res["excluded"]], ["silk_overlap"])  # kept apart
        self.assertEqual(res["not_raised"], ["silk_overlap"])  # KiCad still ignores it: it cannot be judged
        self.assertIn("--refill-zones", seen["cmd"])
        self.assertIn("--all-track-errors", seen["cmd"])  # never only a track's first violation
        self.assertTrue(raw_out.is_file())
        self.assertEqual(tree(), before)  # work/, candidates and reports untouched (raw report is new)

    def strict(self, pro_text, report=None, files=None, rules=None, **kw):
        """strict_drc of work's board with KiCad stubbed: (result, what the stub saw, run folder); `rules` are
        run-relative paths."""
        run_dir = temp_run(self, {"work/proj/p.kicad_pro": pro_text, "work/proj/p.kicad_pcb": "work-board",
                                  "work/proj/p.kicad_dru": "(version 1)", **(files or {})})
        if rules is not None:
            kw["rules"] = tuple(run_dir / r for r in rules)
        seen = {}

        def fake_run_cmd(cmd, **k):
            pcb, raw = Path(cmd[-1]), Path(cmd[cmd.index("--output") + 1])
            dru = pcb.with_suffix(".kicad_dru")
            seen.update(cmd=[str(c) for c in cmd], dru=dru.read_text() if dru.exists() else None,
                        pro=json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8")))
            raw.write_text(json.dumps(report or {"ignored_checks": [], "violations": []}))
            return 0, "", "", 0.1
        run = Run(run_dir)
        with mock.patch.object(acceptance, "run_cmd", fake_run_cmd):
            res = acceptance.strict_drc(run, run.tree("work"), run.project_files("work")["pcb"], "t",
                                        run_dir / "reports/g", **kw)
        return res, seen, run_dir

    def test_null_or_non_object_sections_count_as_empty(self):
        for text in ('{"board": null}', '{"board": []}', '{"board": {"design_settings": null}}',
                     '{"board": {"design_settings": "x"}}', '{"board": {"design_settings": {"rule_severities": null}}}',
                     '{"board": {"design_settings": {"rule_severities": ["a"]}}}', "null", "[]", "{not json"):
            with self.subTest(text):
                res, seen, _ = self.strict(text)
                sev = seen["pro"]["board"]["design_settings"]["rule_severities"]
                self.assertEqual(sev["track_not_centered_on_via"], "error")  # KiCad 10's own ignore, raised
                self.assertIn("track_not_centered_on_via", res["raised"])
        res, seen, _ = self.strict('{"board": {"design_settings": {"rule_severities": {"clearance": "ignore"}, '
                                   '"rules": null}}, "text_variables": {"REV": "B"}}')
        self.assertEqual((seen["pro"]["board"]["design_settings"]["rule_severities"]["clearance"],
                          seen["pro"]["text_variables"]), ("error", {"REV": "B"}))  # the rest is kept as it was

    def test_every_check_kicad_still_ignores_is_not_raised(self):
        res, _, _ = self.strict("{}", {"ignored_checks": [{"key": "a_check_kai_does_not_know"}, {"key": "hole_clearance"},
                                                          {"description": "no key"}], "violations": []})
        self.assertEqual(res["not_raised"], ["a_check_kai_does_not_know", "hole_clearance"])

    def test_other_rule_files_and_stored_fills(self):
        _, seen, _ = self.strict('{"w": 1}', refill=False)
        self.assertNotIn("--refill-zones", seen["cmd"])
        self.assertEqual((seen["pro"]["w"], seen["dru"]), (1, "(version 1)"))  # the tree's own rule files
        orig = '{"board": {"design_settings": {"rule_severities": {"hole_clearance": "ignore"}}}, "o": 1}'
        res, seen, run_dir = self.strict('{"w": 1}', files={"original/proj/p.kicad_pro": orig},
                                         rules=("original/proj/p.kicad_pro", "original/proj/p.kicad_dru"))
        self.assertEqual((seen["pro"]["o"], seen["dru"]), (1, None))  # only the given files (no .kicad_dru)
        self.assertEqual(seen["pro"]["board"]["design_settings"]["rule_severities"]["hole_clearance"], "error")
        self.assertIn("hole_clearance", res["raised"])
        self.assertEqual(json.loads((run_dir / "work/proj/p.kicad_pro").read_text()), {"w": 1})
        self.assertEqual(json.loads((run_dir / "original/proj/p.kicad_pro").read_text()), json.loads(orig))


# --------------------------------------------------------------------------
# the gate through kai accept / optimize / edit --apply (KiCad steps stubbed)
# --------------------------------------------------------------------------

class RuleEffectTest(unittest.TestCase):
    """Rule files judged by effect: strict DRC of one board under the original's rule files and under others."""

    def test_errors_missing_excluded_or_lowered_under_the_candidate_are_hidden(self):
        base = {"violations": [viol("hole_clearance", "t1", "h1"), viol("hole_clearance", "t1", "h1"),
                               viol("clearance", "t2", "t3"), viol("track_width", "t4"), viol("hole_to_hole", "h1", "h2"),
                               viol("silk_overlap", "s1", "s2", severity="warning")]}
        cand = {"violations": [viol("hole_clearance", "h1", "t1"), viol("clearance", "t2", "t3", severity="warning"),
                               viol("hole_to_hole", "h1", "h2"), viol("hole_to_hole", "h1", "h2")],
                "excluded": [viol("track_width", "t4")]}
        hidden = acceptance.hidden_violations(base, cand)
        self.assertEqual([(v["type"], v["under_candidate"]) for v in hidden],
                         [("hole_clearance", "missing"), ("clearance", "warning"), ("track_width", "excluded")])

    def effect(self, files, results=None):
        """rule_effect of work's board with strict_drc stubbed: (result, strict runs made, run folder, rerun)."""
        run_dir = temp_run(self, {"original/proj/p.kicad_pro": "{}", "work/proj/p.kicad_pro": "{}",
                                  "work/proj/p.kicad_pcb": "board", **files})
        run, calls = Run(run_dir), []
        self.raise_also, self.judged = [], []

        def fake_strict(run_, src, pcb, tag, out, *, rules=None, refill=True, raise_also=frozenset()):
            calls.append((tag, tuple(Path(p).relative_to(run_dir).as_posix() for p in rules), refill))
            self.raise_also.append(set(raise_also))
            self.judged.append(Path(pcb).name)
            return {"raised": ["hole_clearance"], "not_raised": [], "violations": (results or {})[tag.split("-")[-1]],
                    "excluded": [], "seconds": 0.5}

        def fake_refill(run_, src, pcb, tag, out):
            self.refills = getattr(self, "refills", []) + [(Path(src).name, tag)]
            filled = run_dir / "scratch/refilled.kicad_pcb"
            filled.parent.mkdir(parents=True, exist_ok=True)
            filled.write_text(Path(pcb).read_text())
            return filled

        def fake_restore(run_, pcb, restore, out, tag):
            self.restored = getattr(self, "restored", []) + [(Path(pcb).name, restore)]
            return Path(pcb).with_name("restored.kicad_pcb")

        def rerun():
            with mock.patch.object(acceptance, "strict_drc", fake_strict), \
                    mock.patch.object(acceptance, "refilled_board", fake_refill), \
                    mock.patch.object(acceptance, "restored_clearances", fake_restore):
                return acceptance.rule_effect(run, run.tree("work"), run.project_files("work")["pcb"],
                                              run.reports / "final-rules", "final")
        return rerun(), calls, run_dir, rerun

    def test_rule_files_identical_to_the_originals_are_not_run(self):
        res, calls, _, _ = self.effect({"original/proj/p.kicad_dru": "(version 1)", "work/proj/p.kicad_dru": "(version 1)"})
        self.assertEqual((res["relaxed"], calls), ([], []))
        self.assertIn("skipped", res)

    def test_hidden_violations_become_relaxed_items_and_the_runs_are_reused(self):
        results = {"original": [viol("hole_clearance", "t1", "h1"), viol("clearance", "t2", "t3")],
                   "candidate": [viol("clearance", "t2", "t3")]}
        res, calls, run_dir, rerun = self.effect({"work/proj/p.kicad_dru": '(version 1) (rule "quiet" (severity ignore))'},
                                                 results)
        self.assertEqual(res["relaxed"], ["rule change hides hole_clearance ×1"])
        self.assertEqual(res["hidden_by_type"], {"hole_clearance": 1})
        self.assertEqual(calls, [("rules-final-original", ("original/proj/p.kicad_pro", "original/proj/p.kicad_dru"), False),
                                 ("rules-final-candidate", ("work/proj/p.kicad_pro", "work/proj/p.kicad_dru"), False)])
        self.assertEqual(rerun(), res)
        self.assertEqual(len(calls), 2)  # nothing changed: the stored result is reused
        cache = run_dir / "reports/final-rules/rule-effect-final.json"
        cache.write_text(cache.read_text(encoding="utf-8")[:-20], encoding="utf-8")
        self.assertEqual(rerun(), res)
        self.assertEqual(len(calls), 4)  # a truncated record is no result
        with mock.patch.object(check_inputs, "KICAD_CLI", run_dir / "run.json"):  # another KiCad build
            rerun()
        self.assertEqual(len(calls), 6)
        (run_dir / "work/proj/p.kicad_pcb").write_text("board, edited")
        rerun()
        self.assertEqual(len(calls), 8)

    def test_tightened_rules_hide_nothing(self):
        same = [viol("hole_clearance", "t1", "h1")]
        res, calls, _, _ = self.effect({"work/proj/p.kicad_pro": '{"board": {"design_settings": {"rules": '
                                                                 '{"min_hole_clearance": 0.3}}}}'},
                                       {"original": same, "candidate": same + [viol("clearance", "t2", "t3")]})
        self.assertEqual((res["relaxed"], res["hidden_by_type"], len(calls)), ([], {}, 2))

    def test_one_refill_under_the_trees_rules_is_judged_with_every_check_either_side_ignores_raised(self):
        sev = lambda s: json.dumps({"board": {"design_settings": {"rule_severities": s}}})  # noqa: E731
        res, calls, _, _ = self.effect(
            {"original/proj/p.kicad_pro": sev({"hole_clearance": "ignore", "hole_to_hole": "ignore"}),
             "work/proj/p.kicad_pro": sev({"hole_clearance": "warning", "hole_to_hole": "warning",
                                           "track_dangling": "ignore"})},
            {"original": [viol("hole_clearance", "t1", "h1")], "candidate": [viol("hole_clearance", "t1", "h1")]})
        self.assertEqual(self.refills, [("work", "rules-final-fill")])  # zones refilled once, as work's DRC would
        self.assertEqual(self.judged, ["refilled.kicad_pcb"] * 2)  # both runs judge that same copper
        for raised in self.raise_also:
            self.assertTrue({"hole_clearance", "hole_to_hole", "track_dangling",
                             "track_not_centered_on_via"} <= raised)  # ignored by either side or by KiCad's default
        self.assertEqual(self.raise_also[0], self.raise_also[1])
        self.assertEqual(res["relaxed"], [])

    def test_unconnected_items_and_kept_exclusions(self):
        base = {"violations": [viol("hole_to_hole", "s1", "s2"), viol("track_dangling", "t1")],
                "unconnected": [viol("unconnected_items", "v2", "z1")]}
        cand = {"violations": [], "unconnected": [],
                "excluded": [viol("hole_to_hole", "s2", "s1"), viol("track_dangling", "t1")]}
        hidden = acceptance.hidden_violations(base, cand, kept=lambda v: v["type"] == "hole_to_hole")
        self.assertEqual([(v["type"], v["under_candidate"]) for v in hidden],
                         [("track_dangling", "excluded"), ("unconnected_items", "missing")])

    def test_board_file_clearance_settings_are_judged_by_effect_even_with_identical_rule_files(self):
        orig = facts(fps=[fp("f1", "R1"), fp("f2", "R2", pads=(("1", "A", "q1"), ("2", "B", "q2")))])
        work = copy.deepcopy(orig)
        work["footprints"][0]["pads"][1]["clearance"] = 0.05
        with mock.patch.object(acceptance, "board_facts",
                               lambda pcb, out: copy.deepcopy(orig if "original" in Path(pcb).parts else work)):
            res, calls, _, _ = self.effect({"original/proj/p.kicad_pcb": "orig-board"},
                                           {"original": [viol("clearance", "t1", "p2"), viol("clearance", "p1", "p2")],
                                            "candidate": []})
        self.assertEqual(self.refills, [("work", "rules-final-fill")])  # refilled under the board's own settings
        self.assertEqual(self.restored, [("refilled.kicad_pcb", {"pads": {"p2": None}, "footprints": {}, "zones": {}})])
        self.assertEqual(calls, [("rules-final-original", ("original/proj/p.kicad_pro", "original/proj/p.kicad_dru"), False),
                                 ("rules-final-candidate", ("work/proj/p.kicad_pro", "work/proj/p.kicad_dru"), False)])
        self.assertEqual(self.judged, ["restored.kicad_pcb", "refilled.kicad_pcb"])  # the original's settings, then as is
        self.assertEqual(res["relaxed"], ["clearance setting change hides clearance ×2",
                                          "clearance override added on pad R1.2: none -> 0.05 mm (board file)"])
        self.assertTrue(res["original_clearances_restored"])

    def test_identical_rule_files_and_clearance_settings_are_not_run(self):
        orig = facts(fps=[fp("f1", "R1")])
        with mock.patch.object(acceptance, "board_facts", lambda pcb, out: copy.deepcopy(orig)):
            res, calls, _, _ = self.effect({"original/proj/p.kicad_pcb": "orig-board"})
        self.assertEqual((res["relaxed"], calls, getattr(self, "restored", [])), ([], [], []))
        self.assertIn("skipped", res)

    def test_rule_and_clearance_changes_together(self):
        orig = facts(fps=[fp("f1", "R1")])
        work = copy.deepcopy(orig)
        work["footprints"][0]["clearance"] = 0.3
        with mock.patch.object(acceptance, "board_facts",
                               lambda pcb, out: copy.deepcopy(orig if "original" in Path(pcb).parts else work)):
            res, calls, _, _ = self.effect({"original/proj/p.kicad_pcb": "orig-board",
                                            "work/proj/p.kicad_dru": '(version 1) (rule "quiet" (severity ignore))'},
                                           {"original": [viol("hole_clearance", "t1", "h1")], "candidate": []})
        self.assertEqual(self.restored, [("refilled.kicad_pcb", {"pads": {}, "footprints": {"f1": None}, "zones": {}})])
        self.assertEqual(res["relaxed"][0], "rule or clearance setting change hides hole_clearance ×1")


def pads_nc(f: dict, nc: float) -> dict:
    """A footprint's pads with their net class clearance (kicad_ops facts) set to `nc`."""
    for p in f["pads"]:
        p["netclass_clearance"] = nc
    return f


def czone(id_, clearance, nc=0.2, keepout=False):
    return dict(zone(id_, "GND", {"F.Cu": ("s1", 0.0)}, keepout=keepout), name=id_.upper(),
                clearance=None if keepout else clearance, netclass_clearance=None if keepout else nc)


class OverrideRelaxationsTest(unittest.TestCase):
    """Board file clearance settings against the original board, by KIID, else by identity for items placed again:
    a relaxation where the clearance KiCad enforces goes down (pad and footprint overrides, zone clearances)."""

    def test_overrides_added_lowered_or_removed_above_the_net_class_relax(self):
        orig = facts(fps=[pads_nc(fp(f"f{n}", f"R{n}", pads=(("1", "A", f"p{n}1"), ("2", "B", f"p{n}2"))), 0.2)
                          for n in (1, 2, 3, 5, 6)])
        orig["footprints"][1]["clearance"] = 0.3
        orig["footprints"][2]["pads"][0]["clearance"] = 0.2
        orig["footprints"][2]["pads"][1]["clearance"] = 0.2
        orig["footprints"][3]["pads"][1]["clearance"] = 0.5
        orig["footprints"][4]["clearance"] = 0.4
        orig["footprints"][4]["pads"][0]["clearance"] = 0.1  # its own: the footprint's does not reach it
        cand = copy.deepcopy(orig)
        cand["min_hole_clearance"] = 0.25
        cand["footprints"][0]["pads"][0]["clearance"] = 0.5  # new: KiCad uses it instead of the net class
        cand["footprints"][1]["clearance"] = 0.25  # lowered, on both pads: listed once
        cand["footprints"][2]["pads"][0]["clearance"] = 0.3  # raised
        cand["footprints"][2]["pads"][1]["clearance"] = None  # removed at the net class: back to 0.2
        cand["footprints"][3]["pads"][1]["clearance"] = None  # removed above the net class
        cand["footprints"][4]["clearance"] = None  # removed: R6.2 falls back to its net class
        cand["footprints"].append(fp("f4", "R4", pads=(("1", "A", "p41"),)))
        cand["footprints"][5]["clearance"] = 0.1  # a new footprint with an override
        res = acceptance.override_relaxations(orig, cand)
        rest = "; net class clearance 0.2 mm, board minimum hole clearance 0.25 mm (board file)"
        self.assertEqual(res["relaxed"], ["clearance override added on pad R1.1: none -> 0.5 mm (board file)",
                                          "clearance override lowered on footprint R2: 0.3 mm -> 0.25 mm (board file)",
                                          f"clearance override removed on pad R5.2: 0.5 mm -> none{rest}",
                                          f"clearance override removed on footprint R6: 0.4 mm -> none{rest}",
                                          "clearance override added on footprint R4: none -> 0.1 mm (board file)"])
        self.assertEqual(res["changed"], ["clearance override raised on pad R3.1: 0.2 mm -> 0.3 mm (board file)",
                                          f"clearance override removed on pad R3.2: 0.2 mm -> none{rest}"])
        self.assertEqual(res["restore"], {"pads": {"p11": None, "p31": 0.2, "p32": 0.2, "p52": 0.5},
                                          "footprints": {"f2": 0.3, "f6": 0.4}, "zones": {}})
        self.assertEqual(acceptance.override_relaxations(orig, orig),
                         {"relaxed": [], "changed": [], "restore": {"pads": {}, "footprints": {}, "zones": {}}})

    def test_a_removed_override_below_the_net_class_relaxes_only_above_the_minimum_hole_clearance(self):
        orig = facts(fps=[pads_nc(fp("f1", "R1"), 0.2)])
        orig["footprints"][0]["pads"][1]["clearance"] = 0.15
        cand = copy.deepcopy(orig)
        cand["footprints"][0]["pads"][1]["clearance"] = None
        for hmin, bucket in ((0.25, "changed"), (0.1, "relaxed")):  # KiCad sets hole clearance by the override too
            res = acceptance.override_relaxations(orig, dict(cand, min_hole_clearance=hmin))
            self.assertEqual([k for k in ("relaxed", "changed") if res[k]], [bucket], res)

    def test_the_board_minimum_floors_a_lowered_override(self):
        orig = facts(fps=[fp("f1", "R1")])
        orig["footprints"][0]["pads"][0]["clearance"] = 0.05
        cand = copy.deepcopy(orig)
        cand["footprints"][0]["pads"][0]["clearance"] = 0.03
        floored = acceptance.override_relaxations(orig, dict(cand, min_clearance=0.1, min_hole_clearance=0.25))
        self.assertEqual((floored["relaxed"], floored["changed"]),
                         ([], ["clearance override lowered (at or below the board minimums, 0.1 mm) on pad R1.1: "
                               "0.05 mm -> 0.03 mm (board file)"]))
        self.assertEqual(len(acceptance.override_relaxations(orig, cand)["relaxed"]), 1)  # no board minimum

    def test_zone_clearances_count_above_the_net_class(self):
        orig = facts(zones=[czone("z1", 0.5), czone("z2", 0.15), czone("z3", 0.3), czone("z4", 0.2),
                            czone("k1", None, keepout=True)])
        cand = facts(zones=[czone("z1", 0.2), czone("z2", 0.1), czone("z3", 0.25), czone("z4", 0.4),
                            czone("k1", None, keepout=True), czone("z5", 0.0)])
        res = acceptance.override_relaxations(orig, cand)
        self.assertEqual(res["relaxed"], [
            "zone clearance lowered on zone Z1 (GND, F.Cu): 0.5 mm -> 0.2 mm; net class clearance 0.2 mm (board file)",
            "zone clearance lowered on zone Z3 (GND, F.Cu): 0.3 mm -> 0.25 mm; net class clearance 0.2 mm (board file)"])
        self.assertEqual(res["changed"], [
            "zone clearance lowered on zone Z2 (GND, F.Cu): 0.15 mm -> 0.1 mm; net class clearance 0.2 mm (board file)",
            "zone clearance raised on zone Z4 (GND, F.Cu): 0.2 mm -> 0.4 mm; net class clearance 0.2 mm (board file)"])
        self.assertEqual(res["restore"]["zones"], {"z1": 0.5, "z2": 0.15, "z3": 0.3, "z4": 0.2})

    def test_custom_clearance_rules_leave_removed_overrides_and_zones_to_the_effect(self):
        orig = facts(fps=[pads_nc(fp("f1", "R1"), 0.2)], zones=[czone("z1", 0.5)])
        orig["footprints"][0]["pads"][1]["clearance"] = 0.5
        cand = copy.deepcopy(orig)
        cand["footprints"][0]["pads"][1]["clearance"] = None
        cand["footprints"][0]["pads"][0]["clearance"] = 0.3
        cand["zones"][0]["clearance"] = 0.2
        res = acceptance.override_relaxations(orig, cand, custom_rules=True)
        self.assertEqual(res["relaxed"], ["clearance override added on pad R1.1: none -> 0.3 mm (board file)"])
        self.assertEqual(len(res["changed"]), 2)
        self.assertTrue(all(c.endswith("custom clearance rules decide, judged by effect (board file)")
                            for c in res["changed"]), res["changed"])
        self.assertEqual(res["restore"], {"pads": {"p1": None, "p2": 0.5}, "footprints": {}, "zones": {"z1": 0.5}})

    def test_items_placed_again_under_new_kiids_are_matched_by_identity(self):
        orig = facts(fps=[pads_nc(fp("f1", "R1", pads=(("1", "A", "a1"), ("2", "B", "a2"))), 0.2),
                          pads_nc(fp("f2", "R2", pos=(20.0, 10.0), pads=(("1", "A", "b1"), ("2", "B", "b2"))), 0.2)],
                     zones=[czone("z1", 0.5)])
        orig["footprints"][0]["pads"][1]["clearance"] = 0.5
        orig["footprints"][1]["pads"][0]["clearance"] = 0.4
        cand = copy.deepcopy(orig)
        r1 = cand["footprints"][0]  # deleted and placed again: new footprint and pad KIIDs, R1.2's override gone
        r1["id"] = "g1"
        for p, pid in zip(r1["pads"], ("q1", "q2")):
            p["id"] = pid
        r1["pads"][1]["clearance"] = None
        r2 = cand["footprints"][1]  # keeps its KIID; its pads made again, R2.1 moved with its override lowered
        for p, pid in zip(r2["pads"], ("s1", "s2")):
            p["id"] = pid
        r2["pads"][0].update(pos=[20.0, 11.0], clearance=0.3)
        cand["zones"][0].update(id="y1", name="Y1", clearance=0.2)  # redrawn under a new KIID and name
        res = acceptance.override_relaxations(orig, dict(cand, min_hole_clearance=0.25))
        self.assertEqual(res["relaxed"], [
            "clearance override removed on pad R1.2: 0.5 mm -> none; net class clearance 0.2 mm, board minimum hole "
            "clearance 0.25 mm (board file)",
            "clearance override lowered on pad R2.1: 0.4 mm -> 0.3 mm (board file)",
            "zone clearance lowered on zone Y1 (GND, F.Cu): 0.5 mm -> 0.2 mm; net class clearance 0.2 mm (board file)"])
        self.assertEqual(res["changed"], [])
        self.assertEqual(res["restore"], {"pads": {"q2": 0.5, "s1": 0.4}, "footprints": {}, "zones": {"y1": 0.5}})

    def test_overrides_without_a_counterpart(self):
        """An original override no new item can be told apart for relaxes (nothing can carry it over to be judged);
        one whose pad or zone is gone with no new one is a change, and a footprint gone whole is no change here."""
        def holes(fid, ref, ids, x0):
            f = pads_nc(fp(fid, ref, pos=(x0, 10.0), pads=(("", "", ids[0]), ("", "", ids[1]))), 0.2)
            for p in f["pads"]:
                p["clearance"] = 0.7
            return f
        orig = facts(fps=[holes("f1", "SW1", ("a1", "a2"), 10.0), holes("f2", "SW2", ("b1", "b2"), 30.0),
                          holes("f3", "SW3", ("c1", "c2"), 50.0)], zones=[czone("z1", 0.5), czone("z2", 0.5)])
        orig["zones"][1]["net"] = "B"
        cand = copy.deepcopy(orig)
        sw1 = cand["footprints"][0]  # placed again 1 mm lower: two unnumbered holes of one form, not told apart
        sw1["id"] = "g1"
        for p, pid in zip(sw1["pads"], ("q1", "q2")):
            p.update(id=pid, clearance=None, pos=[p["pos"][0], 11.0])
        cand["footprints"][1]["pads"].pop()  # SW2 lost a hole
        del cand["footprints"][2]  # SW3 is gone
        cand["zones"] = [czone("y1", 0.2), czone("y2", 0.2)]  # two new GND zones; the net B zone is gone
        res = acceptance.override_relaxations(orig, cand)
        tail = "has no counterpart that kai can tell apart from the"
        self.assertEqual(res["relaxed"], [
            f"clearance override 0.7 mm on pad SW1 at 10, 10 {tail} footprint's new pads, so it cannot be judged: "
            "keep the original or carry the override over (board file)",
            f"clearance override 0.7 mm on pad SW1 at 11, 10 {tail} footprint's new pads, so it cannot be judged: "
            "keep the original or carry the override over (board file)",
            f"zone clearance 0.5 mm of zone Z1 (GND, F.Cu) {tail} net's new zones, and Y1, Y2 on its layers enforce "
            "less, so it cannot be judged: keep the original zone or carry the clearance over (board file)"])
        self.assertEqual(res["changed"], ["pad SW2 at 31, 10 removed with its clearance override 0.7 mm (board file)",
                                          "zone Z2 (B, F.Cu) removed with its clearance 0.5 mm; no new zone of the "
                                          "net on its layers enforces less (board file)"])
        self.assertEqual(res["restore"], {"pads": {}, "footprints": {}, "zones": {}})

    def test_a_zone_gone_relaxes_only_where_a_new_one_of_its_net_and_layers_enforces_less(self):
        orig = facts(zones=[czone("z1", 0.5)])
        for new, bucket in (([dict(czone("y1", 0.5), layers=["B.Cu"])], "changed"),  # redrawn on B.Cu, kept
                            ([czone("y1", 0.5), czone("y2", 0.6)], "changed"),  # split in two that keep it
                            ([dict(czone("y1", 0.2), layers=["B.Cu"])], "changed"),  # lower, on another layer
                            ([czone("y1", 0.5), czone("y2", 0.3)], "relaxed")):  # one half enforces less
            with self.subTest(new=[(z["id"], z["layers"], z["clearance"]) for z in new]):
                res = acceptance.override_relaxations(orig, facts(zones=new))
                self.assertEqual([k for k in ("relaxed", "changed") if res[k]], [bucket], res)

    def test_a_pad_override_whose_removal_tightens_needs_no_counterpart(self):
        orig = facts(fps=[pads_nc(fp("f1", "SW1", pads=(("", "", "a1"), ("", "", "a2"))), 0.2)])
        for p in orig["footprints"][0]["pads"]:
            p["clearance"] = 0.1  # below the net class and the minimum hole clearance
        cand = copy.deepcopy(orig)
        sw1 = cand["footprints"][0]  # placed again 1 mm lower without the overrides
        sw1["id"] = "g1"
        for p, pid in zip(sw1["pads"], ("q1", "q2")):
            p.update(id=pid, clearance=None, pos=[p["pos"][0], 11.0])
        cand["min_hole_clearance"] = 0.25
        res = acceptance.override_relaxations(orig, cand)
        self.assertEqual((res["relaxed"], len(res["changed"])), ([], 2))
        self.assertEqual(len(acceptance.override_relaxations(orig, cand, custom_rules=True)["relaxed"]), 2)

    def test_footprints_placed_again_under_another_or_a_shared_reference(self):
        def r(fid, ref, pids, pos=(10.0, 10.0)):
            return pads_nc(fp(fid, ref, pos=pos, pads=(("1", "A", pids[0]), ("2", "B", pids[1]))), 0.2)
        orig = facts(fps=[r("f1", "R1", ("a1", "a2"))])
        orig["footprints"][0]["pads"][1]["clearance"] = 0.5
        res = acceptance.override_relaxations(orig, facts(fps=[r("g1", "R9", ("q1", "q2"))]))  # same place, as R9
        self.assertEqual(res["relaxed"], ["clearance override removed on pad R9.2: 0.5 mm -> none; net class "
                                          "clearance 0.2 mm, board minimum hole clearance 0 mm (board file)"])
        self.assertEqual(res["restore"]["pads"], {"q2": 0.5})
        orig["footprints"].append(r("f2", "R1", ("b1", "b2"), pos=(20.0, 10.0)))  # two named R1, both moved
        res = acceptance.override_relaxations(orig, facts(fps=[r("g1", "R1", ("q1", "q2"), pos=(10.0, 15.0)),
                                                               r("g2", "R1", ("s1", "s2"), pos=(20.0, 15.0))]))
        self.assertEqual(res["relaxed"], ["clearance override 0.5 mm on pad R1.2 has no counterpart that kai can tell "
                                          "apart from the new footprints named R1, so it cannot be judged: keep the "
                                          "original or carry the override over (board file)"])

    def test_custom_clearance_rules_are_found_in_kicad_dru_text(self):
        with tempfile.TemporaryDirectory() as t:
            dru = Path(t, "p.kicad_dru")
            self.assertFalse(acceptance._custom_clearance_rules(dru))  # no file
            dru.write_text('(version 1)\n(rule "w" (constraint track_width (min 0.3mm)))\n')
            self.assertFalse(acceptance._custom_clearance_rules(dru))
            for c in ("clearance (min 0.1mm)", "hole_clearance (min 0.1mm)"):
                dru.write_text(f'(version 1)\n(rule "c" (constraint {c}) (condition "A.NetName == \'GND\'"))\n')
                self.assertTrue(acceptance._custom_clearance_rules(dru), c)


class StyleGateTest(unittest.TestCase):
    """Routing style violations on added or changed copper block only in runs whose profile defines a style."""
    OFF = seg("t9", "A", (10, 10), (13, 13))  # 45 degrees

    def gate(self, profile):
        g = GateStubs(self)
        run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "work-board", "work/proj/p.kicad_pro": "{}",
                                  "candidates/c1/p.kicad_pcb": "cand-board"}, meta={"profile": profile})
        g.facts["work-board"] = facts([seg("t1", "B", (10, 20), (14, 24))], fps=[fp("f1", "R1")])  # old, off-angle
        g.facts["cand-board"] = facts([seg("t1", "B", (10, 20), (14, 24)), self.OFF], fps=[fp("f1", "R1")])
        return acceptance.acceptance_gate(Run(run_dir), run_dir / "reports/acc", targets={"A"},
                                          cand_pcb=run_dir / "candidates/c1/p.kicad_pcb")

    def test_an_off_angle_segment_on_new_copper_blocks_in_a_styled_run(self):
        res = self.gate({"style": {"angle": 90, "fillet_radius_mm": 0.25}})
        self.assertEqual(len(res["blocking"]), 1)
        self.assertIn("routing style of the run profile", res["blocking"][0])
        self.assertEqual(res["diagnostics"]["style"]["new_by_kind"], {"segment_off_angle": 1})
        self.assertEqual(res["diagnostics"]["style"]["existing_by_kind"], {"segment_off_angle": 1})  # t1: reported
        self.assertEqual(acceptance.gate_summary(res)["style_new"], {"segment_off_angle": 1})

    def test_without_a_style_the_same_segment_does_not_block(self):
        res = self.gate({})
        self.assertEqual(res["blocking"], [])
        self.assertEqual(res["diagnostics"]["style"], {"style": None})
        self.assertNotIn("style_new", acceptance.gate_summary(res))

    def test_the_gate_hands_the_base_board_to_the_style_check(self):
        seen = {}

        def spy(style, cand_facts, base_facts):
            seen.update(style=style, cand=cand_facts, base=base_facts)
            return {"blocking": [], "diagnostics": {"style": style}}
        with mock.patch.object(acceptance, "style_gate_check", spy):
            self.gate({"style": {"angle": 90}})
        self.assertEqual(seen["style"], {"angle": 90, "fillet_radius_mm": None})
        self.assertEqual([t["id"] for t in seen["base"]["tracks"]], ["t1"])  # work's facts
        self.assertEqual([t["id"] for t in seen["cand"]["tracks"]], ["t1", "t9"])


def severities_pro(severities: dict) -> str:
    return json.dumps({"board": {"design_settings": {"rule_severities": severities}}})


class StrictRaiseTest(unittest.TestCase):
    """The gate's strict runs, of work and of the candidate, raise every check the original project, work or the
    candidate ignores, so no rule change takes a check out of strict DRC; the work baseline is cached per set."""
    ORIGINAL = {"hole_clearance": "ignore", "hole_to_hole": "ignore"}
    WORK = {"hole_clearance": "warning", "hole_to_hole": "ignore"}  # an applied edit set hole_clearance to warning

    def setUp(self):
        self.g = GateStubs(self)
        self.run_dir = temp_run(self, {"original/proj/p.kicad_pro": severities_pro(self.ORIGINAL),
                                       "work/proj/p.kicad_pro": severities_pro(self.WORK),
                                       "work/proj/p.kicad_pcb": "work-board", "candidates/c1/p.kicad_pcb": "cand-board"})
        self.g.facts["work-board"] = facts(fps=[fp("f1", "R1")])
        self.g.facts["cand-board"] = facts([seg("t1", "A", (1, 1), (5, 1))], fps=[fp("f1", "R1")])
        self.kicad_off = {k for k, v in acceptance.KICAD10_DEFAULTS["drc_severities"].items() if v == "ignore"}

    def test_the_union_of_the_original_work_and_the_candidate(self):
        run, copy_root = Run(self.run_dir), self.run_dir / "scratch/edit/e1"
        (copy_root / "proj").mkdir(parents=True)
        (copy_root / "proj/p.kicad_pro").write_text(
            severities_pro({"hole_clearance": "warning", "hole_to_hole": "warning", "track_dangling": "ignore"}))
        self.assertEqual(acceptance.strict_raise(run), {"hole_clearance", "hole_to_hole"} | self.kicad_off)
        self.assertEqual(acceptance.strict_raise(run, copy_root),
                         {"hole_clearance", "hole_to_hole", "track_dangling"} | self.kicad_off)

    def test_both_runs_of_a_routing_candidate_raise_the_checks_the_original_ignores(self):
        run = Run(self.run_dir)
        acceptance.acceptance_gate(run, self.run_dir / "reports/acc", targets={"A"},
                                   cand_pcb=self.run_dir / "candidates/c1/p.kicad_pcb")
        expected = {"hole_clearance", "hole_to_hole"} | self.kicad_off  # work only warns about hole_clearance
        self.assertEqual(self.g.strict_runs, [("work", expected), ("candidate", expected)])

    def test_both_runs_of_an_edit_raise_the_checks_its_copy_ignores_too(self):
        run = Run(self.run_dir)
        edit.edit_prepare(run, "e1")
        root = self.run_dir / "scratch/edit/e1"
        (root / "proj/p.kicad_pcb").write_text("cand-board")
        (root / "proj/p.kicad_pro").write_text(severities_pro({**self.WORK, "track_dangling": "ignore"}))
        with mock.patch.object(sys, "stdout", io.StringIO()):
            edit.edit_check(run, "e1")
        expected = {"hole_clearance", "hole_to_hole", "track_dangling"} | self.kicad_off
        self.assertEqual([r for r in self.g.strict_runs if not r[0].startswith("rules-")],
                         [("work", expected), ("candidate", expected)])

    def test_the_work_baseline_is_cached_per_raised_set(self):
        run, a, b = Run(self.run_dir), {"hole_clearance"}, {"hole_clearance", "track_dangling"}
        for checks in (a, a, b, a, None):
            acceptance.strict_baseline(run, checks)
        self.assertEqual(self.g.strict_runs, [("work", a), ("work", b), ("work", a),
                                              ("work", acceptance.strict_raise(run))])


class DrcInputsTest(unittest.TestCase):
    """The cached work baselines (normal and strict DRC) follow every file DRC reads, subsheets included."""

    def test_any_drc_input_alone_refreshes_both_baselines(self):
        run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "board", "work/proj/p.kicad_pro": "{}",
                                  "work/proj/p.kicad_sch": '(kicad_sch (sheet (property "Sheetfile" "sub/s.kicad_sch")))',
                                  "work/proj/sub/s.kicad_sch": "(kicad_sch)", "work/proj/notes.txt": "x"})
        run, runs = Run(run_dir), Counter()
        drc = {"by_severity": {}, "by_type": {}, "unconnected_count": 0, "parity_count": 0}
        def run_drc(pcb, out, label):
            runs.update(["drc"])
            for name in (f"drc-{label}.raw.json", f"drc-{label}.json"):
                core.write_json(out / name, drc)
            return drc
        stubs = {"board_facts": lambda pcb, out: core.write_json(out, {}) or {}, "run_drc": run_drc,
                 "compute_metrics": lambda f, pro: {"totals": {}, "netclass_width_violations": []}}
        strict = lambda *a, **k: runs.update(["strict"]) or {"raised": [], "not_raised": [], "violations": []}  # noqa: E731
        with mock.patch.multiple(routing, **stubs), mock.patch.object(acceptance, "strict_drc", strict):
            def both():
                routing.baseline_record(run)
                acceptance.strict_baseline(run)
                return dict(runs)
            self.assertEqual(both(), {"drc": 1, "strict": 1})
            self.assertEqual(both(), {"drc": 1, "strict": 1})  # cached
            (run_dir / "work/proj/notes.txt").write_text("y")  # DRC does not read it
            self.assertEqual(both(), {"drc": 1, "strict": 1})
            for n, (rel, text) in enumerate([("sub/s.kicad_sch", "(kicad_sch (x))"), ("p.kicad_dru", "(version 1)"),
                                             ("fp-lib-table", "(fp_lib_table)"), ("p.kicad_pro", '{"a": 1}'),
                                             ("p.kicad_sch", '(kicad_sch (sheet (property "Sheetfile" "sub/s.kicad_sch")) (y))'),
                                             ("p.kicad_pcb", "board 2")], start=2):
                with self.subTest(rel):
                    (run_dir / "work/proj" / rel).write_text(text)
                    self.assertEqual(both(), {"drc": n, "strict": n})


class AcceptPathTest(unittest.TestCase):
    CID = "001-freerouting-full"

    def setUp(self):
        self.g = GateStubs(self)
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "work-board", "work/proj/p.kicad_pro": "{}",
                                       f"candidates/{self.CID}/project/proj/p.kicad_pcb": "cand-board",
                                       f"candidates/{self.CID}/project/proj/p.kicad_pro": "{}"})
        self.record = {"id": self.CID, "engine": "freerouting", "route": {"ok": True}, "ripup_nets": [],
                       "excluded_nets": [], "dir": "elsewhere", "pcb": "elsewhere",
                       "evaluation": {**copy.deepcopy(EV_OK), "totals": {}, "integrity": OK_INTEGRITY}}
        self.write_record()
        self.g.facts["work-board"] = facts(fps=[fp("f1", "R1")])
        self.g.facts["cand-board"] = facts([seg("t1", "A", (1, 1), (5, 1))], fps=[fp("f1", "R1")])

    def write_record(self):
        (self.run_dir / "candidates" / self.CID / "candidate.json").write_text(json.dumps(self.record))

    def accept(self, allow=False):
        out = Captured()
        with mock.patch.object(sys, "stdout", out):
            history.cmd_accept(argparse.Namespace(run=str(self.run_dir), candidate="001", reason="reviewed",
                                                  allow_drc_regression=allow))
        return json.loads(out.getvalue())

    def work_pcb(self):
        return (self.run_dir / "work/proj/p.kicad_pcb").read_text()

    def assert_refused(self, *needles):
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err), self.assertRaises(SystemExit):
            self.accept()
        for needle in needles:
            self.assertIn(needle, err.getvalue())
        self.assertEqual(self.work_pcb(), "work-board")
        self.assertFalse((self.run_dir / "snapshots").exists())

    def test_clean_candidate_is_accepted_and_the_gate_report_kept(self):
        out = self.accept()
        self.assertEqual(self.work_pcb(), "cand-board")
        self.assertEqual((out["acceptance"]["blocking"], out["acceptance"]["copper_outside"]), ([], 0))
        rep = json.loads((self.run_dir / f"reports/acceptance-{self.CID}/acceptance.json").read_text())
        self.assertEqual(rep["diagnostics"]["changed_copper"]["tracks"], 1)

    def test_off_board_copper_is_refused(self):
        self.g.facts["cand-board"]["tracks"].append(seg("t2", "MATRIX_COLUMN_0", (-1.85, 3), (9.3, 3), outside=2.9))
        self.assert_refused("acceptance gate refuses", "copper outside the board outline", "MATRIX_COLUMN_0")

    def test_hidden_violation_on_new_copper_is_refused(self):
        self.g.strict["candidate"] = [viol("hole_clearance", "t1", "npth")]
        self.assert_refused("hole_clearance", "strict DRC")

    def test_checks_that_could_not_be_raised_are_refused(self):
        self.g.not_raised = ["hole_clearance"]
        self.assert_refused("could not raise")

    def test_hidden_violation_elsewhere_is_only_reported(self):
        self.g.strict["candidate"] = [viol("hole_clearance", "old-track", "npth")]
        accepted = self.accept()["acceptance"]
        self.assertEqual(accepted["strict_drc_new"], {"hole_clearance": 1})
        self.assertEqual(accepted["strict_drc_review"], {"new": 1, "recheck": 0, "unchanged": 0, "resolved": 0})

    def test_the_refusal_says_which_strict_violations_are_new_and_which_are_known(self):
        hit = [viol("hole_clearance", "t2", f"npth{i}") for i in range(4)]
        self.g.facts["work-board"]["tracks"].append(seg("t2", "A", (1, 20), (3, 20)))
        self.g.facts["cand-board"]["tracks"].append(seg("t2", "A", (1, 21), (3, 21)))
        self.g.strict = {"work": copy.deepcopy(hit[:3]), "candidate": hit}
        run, cand = Run(self.run_dir), self.run_dir / f"candidates/{self.CID}/project/proj/p.kicad_pcb"
        gate = acceptance.acceptance_gate(run, self.run_dir / "reports/acc", cand_pcb=cand)
        self.assertEqual(gate["diagnostics"]["strict_drc"]["new_blocking_status"], ["recheck"] * 3 + ["new"])
        refusal, = [b for b in gate["blocking"] if b.startswith("strict DRC")]
        self.assertIn(": 1 new {'hole_clearance': 1}, 3 known to recheck {'hole_clearance': 3}: new: hole_clearance: ",
                      refusal)
        self.assertEqual(refusal.count("known to recheck: hole_clearance: "), 2)  # three examples, the new one first

    def test_the_gate_compares_with_work_and_with_the_start_of_the_run_and_names_both(self):
        old, new = viol("hole_clearance", "old-track", "npth"), viol("hole_clearance", "old-track", "npth2")
        self.g.strict = {"work": [old, new], "candidate": [new]}
        self.g.unconnected = [viol("unconnected_items", "a", "b")]
        run, cand = Run(self.run_dir), self.run_dir / f"candidates/{self.CID}/project/proj/p.kicad_pcb"

        def strict():
            return acceptance.acceptance_gate(run, self.run_dir / "reports/acc", cand_pcb=cand)["diagnostics"]["strict_drc"]
        found = strict()
        self.assertEqual((found["baseline"], found["since_start"], found["since_start_baseline"]),
                         ("work/ (reports/strict-drc-work.json)", None, None))
        start = {"kicad_version": "10.0.7", "violations": [old], "excluded": [], "unconnected": [],
                 "parity": [viol("net_conflict", "p")], "parity_excluded": []}
        core.write_json(self.run_dir / "reports/strict-drc-baseline.json", start)
        found = strict()
        self.assertEqual(found["breakdown"]["by_type"], {"new": {}, "recheck": {}, "unchanged": {"hole_clearance": 1},
                                                         "resolved": {"hole_clearance": 1}})
        since = {"new_by_type": {"hole_clearance": 1}, "gone_by_type": {"hole_clearance": 1},
                 "unconnected_before": 0, "unconnected_now": 1}
        self.assertEqual(found["since_start"], {**since, "not_compared": "schematic parity"})  # this run has none
        checked = {**start, "violations": [new], "parity": [viol("extra_footprint", "f")],
                   "unconnected": self.g.unconnected}
        self.assertEqual(acceptance.since_start(start, checked),
                         {**since, "new_by_type": {"extra_footprint": 1, "hole_clearance": 1},
                          "gone_by_type": {"hole_clearance": 1, "net_conflict": 1}})
        self.assertEqual(found["since_start_baseline"], "the unmodified copy (reports/strict-drc-baseline.json)")

    def test_arcs_lost_on_nets_not_targeted_are_refused(self):
        self.g.facts["work-board"]["tracks"].append(arc("a1", "A", (1, 10), (2, 11), (3, 10)))
        self.g.facts["cand-board"]["tracks"].append(seg("a1-chord", "A", (1, 10), (3, 10)))
        self.assert_refused("arcs lost", "'A': 1")
        self.record["ripup_nets"] = ["A"]  # a re-route of A was asked for: its arcs may go
        self.write_record()
        self.assertEqual(self.accept()["acceptance"]["arcs_lost"], {"A": 1})

    def bind_evaluation(self):
        self.record["evaluation"]["inputs_sha256"] = check_inputs.digest(routing._drc_inputs(
            Run(self.run_dir), self.run_dir / f"candidates/{self.CID}/project"))
        self.write_record()

    def test_drc_counts_of_another_kicad_are_measured_again(self):
        self.g.cand_drc = {**DRC_OK, "by_severity": {"error": 1}, "by_type": {"error:clearance": 1}}
        with mock.patch.object(check_inputs, "KICAD_CLI", self.run_dir / "run.json"):  # another KiCad build
            self.bind_evaluation()
        self.assert_refused("candidate is worse", "DRC errors 0 -> 1")
        self.bind_evaluation()
        self.accept()

    def test_regressions_still_need_the_flag(self):
        self.record["evaluation"]["drc"] = {**DRC_OK, "by_severity": {"error": 1}, "by_type": {"error:clearance": 1}}
        self.bind_evaluation()
        self.write_record()
        self.assert_refused("candidate is worse", "DRC errors 0 -> 1")
        self.accept(allow=True)
        reason = json.loads((self.run_dir / "run.json").read_text())["accepted"][-1]["reason"]
        self.assertIn("[accepted despite: DRC errors 0 -> 1", reason)

    def test_paths_recorded_in_candidate_json_are_never_used(self):
        outside = self.run_dir.parent / "outside.kicad_pcb"
        outside.write_text("outside-board")
        self.record.update(dir=str(outside.parent), pcb=str(outside))
        self.write_record()
        self.accept()
        self.assertEqual(self.work_pcb(), "cand-board")

    def test_candidate_changed_during_the_check_is_refused(self):
        real = acceptance.acceptance_gate

        def gate_then_change(*a, **k):
            res = real(*a, **k)
            (self.run_dir / "candidates" / self.CID / "project/proj/p.kicad_pcb").write_text("changed")
            return res
        with mock.patch.object(history, "acceptance_gate", gate_then_change):
            self.assert_refused("changed during the acceptance check")


class OptimizePathTest(unittest.TestCase):
    CID = "001-freerouting-opt"

    def setUp(self):
        self.g = GateStubs(self)
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "work-board", "work/proj/p.kicad_pro": "{}",
                                       "original/proj/p.kicad_pcb": "orig-board"})
        work = facts([arc("a1", "A", (1, 10), (2, 11), (3, 10))], fps=[fp("f1", "R1")])
        core.write_json(self.run_dir / "reports/baseline-work/facts-work.json", dict(work, schema=boardmod.FACTS_SCHEMA))
        self.g.facts["work-board"] = work
        self.g.facts["cand-board"] = facts([seg("t9", "A", (1, 10), (3, 10))], fps=[fp("f1", "R1")])
        stubs = {"board_facts": lambda pcb, out: facts(), "baseline_record": lambda run: {"evaluation": EV_OK},
                 "critical_set": lambda run: set(), "make_candidate": self.fake_candidate}
        p = mock.patch.multiple(history, **stubs)
        p.start()
        self.addCleanup(p.stop)

    def fake_candidate(self, run, engine, label, ripup, exclude, a, src_pcb=None, notes=None):
        d = run.path / "candidates" / self.CID
        (d / "project/proj").mkdir(parents=True)
        (d / "project/proj/p.kicad_pcb").write_text("cand-board")
        (d / "metrics.json").write_text(json.dumps({"per_net": {"A": {"length": 0.5, "vias": 0}}}))
        rec = {"id": self.CID, "engine": engine, "ripup_nets": sorted(ripup), "route": {"ok": True}, **(notes or {}),
               "evaluation": {**EV_OK, "totals": {}, "integrity": OK_INTEGRITY}}
        (d / "candidate.json").write_text(json.dumps(rec))
        return rec

    def optimize(self):
        out, err = Captured(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            history.cmd_optimize(argparse.Namespace(run=str(self.run_dir), nets="A", engine="freerouting", label="",
                                                    passes=1, threads=0, timeout=60, min_gain=0.02, via_mm=2.0,
                                                    allow_user_copper=False))
        return json.loads(out.getvalue()), err.getvalue()

    def test_gain_on_a_named_arc_net_is_accepted_with_a_warning(self):
        decision, err = self.optimize()
        self.assertEqual(decision["result"], "ACCEPTED")
        self.assertEqual(decision["arc_nets_replaced"], ["A"])
        self.assertIn("their arcs will be replaced", err)
        self.assertEqual(decision["acceptance"]["arcs_lost"], {"A": 1})  # allowed: A was named
        self.assertEqual((self.run_dir / "work/proj/p.kicad_pcb").read_text(), "cand-board")

    def test_stored_work_facts_of_an_older_layout_are_made_again(self):
        core.write_json(self.run_dir / "reports/baseline-work/facts-work.json", facts(fps=[fp("f1", "R1")]))  # no schema
        made = []

        def fresh(pcb, out):
            made.append((Path(pcb).relative_to(self.run_dir).as_posix(), Path(out).name))
            return dict(self.g.facts["work-board"], schema=boardmod.FACTS_SCHEMA)
        with mock.patch.object(boardmod, "board_facts", fresh):
            decision, _ = self.optimize()
        self.assertEqual(made, [("work/proj/p.kicad_pcb", "facts-work.json")])
        self.assertEqual(decision["arc_nets_replaced"], ["A"])  # the arc of the fresh facts

    def test_off_board_copper_rolls_back(self):
        self.g.facts["cand-board"]["vias"].append(via("v9", "A", (-1.85, 20), outside=0.28))
        decision, _ = self.optimize()
        self.assertEqual(decision["result"], "ROLLED_BACK")
        self.assertTrue(any("copper outside the board outline" in r for r in decision["reasons"]))
        self.assertEqual((self.run_dir / "work/proj/p.kicad_pcb").read_text(), "work-board")

    def test_hidden_violation_rolls_back(self):
        self.g.strict["candidate"] = [viol("hole_clearance", "t9", "npth")]
        decision, _ = self.optimize()
        self.assertEqual(decision["result"], "ROLLED_BACK")
        self.assertTrue(any("strict DRC" in r for r in decision["reasons"]))


class EditPcbGateTest(unittest.TestCase):
    """edit --check / --apply with the real gate on a board change (KiCad steps stubbed)."""

    def setUp(self):
        self.g = GateStubs(self)
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "work-board", "work/proj/p.kicad_pro": "{}"})
        self.g.facts["work-board"] = facts(fps=[fp("f1", "R1")])
        self.g.facts["edited-board"] = facts([seg("t1", "A", (-3, 3), (5, 3), outside=0.6)], fps=[fp("f1", "R1")])

    def test_off_board_copper_refuses_the_edit_despite_approval(self):
        run = Run(self.run_dir)
        root = self.run_dir / "scratch/edit/e1"
        edit.edit_prepare(run, "e1")
        (root / "proj/p.kicad_pcb").write_text("edited-board")
        with mock.patch.object(sys, "stdout", io.StringIO()):
            rep = edit.edit_check(run, "e1")
        self.assertIn("copper outside the board outline", rep["acceptance"]["blocking"][0])
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(sys, "stderr", err), \
                self.assertRaises(SystemExit):
            edit.edit_apply(Run(self.run_dir), "e1", "approved by the user")
        self.assertIn("user approval does not override", err.getvalue())
        self.assertEqual((self.run_dir / "work/proj/p.kicad_pcb").read_text(), "work-board")

    def test_rule_files_that_hide_a_violation_on_the_board_refuse_the_edit(self):
        (self.run_dir / "original/proj").mkdir(parents=True)
        (self.run_dir / "original/proj/p.kicad_pro").write_text("{}")
        self.g.strict["rules-edit-original"] = [viol("hole_clearance", "t-old", "npth")]  # hidden by the copy's rule
        run = Run(self.run_dir)
        edit.edit_prepare(run, "e2")
        (self.run_dir / "scratch/edit/e2/proj/p.kicad_dru").write_text(
            '(version 1)\n(rule "quiet" (constraint hole_clearance (min 0.25mm)) (severity ignore))\n')
        with mock.patch.object(sys, "stdout", io.StringIO()):
            rep = edit.edit_check(run, "e2")
        self.assertEqual(rep["acceptance"]["diagnostics"]["rule_effect"]["hidden_by_type"], {"hole_clearance": 1})
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(sys, "stderr", err), \
                self.assertRaises(SystemExit):
            edit.edit_apply(Run(self.run_dir), "e2", "approved by the user")
        self.assertIn("project rules relaxed", err.getvalue())
        self.assertIn("rule change hides hole_clearance ×1", err.getvalue())
        self.assertFalse((self.run_dir / "work/proj/p.kicad_dru").exists())


class EditRulesGateTest(unittest.TestCase):
    """edit --apply refuses project rules relaxed against the original project's (AGENTS.md rule 3) and applies
    other rule changes."""
    PRO = {"board": {"design_settings": {"rule_severities": {"clearance": "error", "hole_clearance": "ignore"},
                                         "rules": {"min_clearance": 0.2}, "drc_exclusions": []}},
           "net_settings": {"classes": [{"name": "Default", "clearance": 0.2, "track_width": 0.2},
                                        {"name": "Power", "clearance": 0.3, "track_width": 0.5}]}}

    def setUp(self):
        self.run_dir = temp_run(self, {"original/proj/p.kicad_pro": json.dumps(self.PRO),
                                       "work/proj/p.kicad_pro": json.dumps(self.PRO), "work/proj/p.kicad_sch": "sch"})

    def edit_copy(self, change):
        edit.edit_prepare(Run(self.run_dir), "e1")
        pro = copy.deepcopy(self.PRO)
        change(pro)
        (self.run_dir / "scratch/edit/e1/proj/p.kicad_pro").write_text(json.dumps(pro))
        with mock.patch.object(sys, "stdout", io.StringIO()):
            edit.edit_check(Run(self.run_dir), "e1")

    def assert_refused(self, change, needle):
        self.edit_copy(change)
        before = (self.run_dir / "work/proj/p.kicad_pro").read_bytes()
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(sys, "stderr", err), \
                self.assertRaises(SystemExit):
            edit.edit_apply(Run(self.run_dir), "e1", "approved by the user")
        self.assertIn("project rules relaxed", err.getvalue())
        self.assertIn(needle, err.getvalue())
        self.assertEqual((self.run_dir / "work/proj/p.kicad_pro").read_bytes(), before)
        self.assertFalse((self.run_dir / "snapshots").exists())

    def test_lowered_severity_is_refused(self):
        self.assert_refused(lambda p: p["board"]["design_settings"]["rule_severities"].update(clearance="warning"),
                            "clearance")

    def test_added_exclusion_is_refused(self):
        self.assert_refused(lambda p: p["board"]["design_settings"]["drc_exclusions"].append(
            ["clearance|10000000|20000000|00000000-0000-0000-0000-000000000001|"
             "00000000-0000-0000-0000-000000000002", "looks fine"]), "exclusion added")

    def test_decreased_min_rule_is_refused(self):
        self.assert_refused(lambda p: p["board"]["design_settings"]["rules"].update(min_clearance=0.1), "min_clearance")

    def test_removed_net_class_is_refused(self):
        self.assert_refused(lambda p: p["net_settings"]["classes"].pop(), "net class removed: Power")

    def test_loosened_net_class_is_refused(self):
        self.assert_refused(lambda p: p["net_settings"]["classes"][1].update(clearance=0.25),
                            "net class Power clearance")

    def test_tightening_and_other_changes_apply_and_are_reported(self):
        def tighten(p):
            p["board"]["design_settings"]["rules"]["min_clearance"] = 0.25
            p["board"]["design_settings"]["rule_severities"]["hole_clearance"] = "error"
            p["net_settings"]["classes"][1]["track_width"] = 0.6
            p["text_variables"] = {"REV": "B"}
        self.edit_copy(tighten)
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            edit.edit_apply(Run(self.run_dir), "e1", "approved by the user")
        self.assertIn("project rule changes", out.getvalue())
        changed = json.loads((self.run_dir / "reports/edit-e1.json").read_text())["acceptance"]["diagnostics"]["rules"]
        self.assertEqual(changed["relaxed"], [])
        self.assertTrue(any("min_clearance" in c for c in changed["changed"]))
        self.assertTrue(any("hole_clearance" in c for c in changed["changed"]))
        work = json.loads((self.run_dir / "work/proj/p.kicad_pro").read_text())
        self.assertEqual(work["board"]["design_settings"]["rules"]["min_clearance"], 0.25)

    def test_reverting_an_earlier_tightening_to_the_original_value_applies(self):
        tightened = copy.deepcopy(self.PRO)
        tightened["board"]["design_settings"]["rules"]["min_clearance"] = 0.3  # applied by an earlier edit
        tightened["net_settings"]["classes"][1]["clearance"] = 0.4
        (self.run_dir / "work/proj/p.kicad_pro").write_text(json.dumps(tightened))
        self.edit_copy(lambda p: None)  # the copy holds the original's rules again
        with mock.patch.object(sys, "stdout", io.StringIO()):
            edit.edit_apply(Run(self.run_dir), "e1", "approved by the user")
        rules = json.loads((self.run_dir / "reports/edit-e1.json").read_text())["acceptance"]["diagnostics"]["rules"]
        self.assertEqual((rules["relaxed"], rules["changed"]), ([], []))  # judged against the original
        self.assertEqual(json.loads((self.run_dir / "work/proj/p.kicad_pro").read_text()), self.PRO)


class FinalVerdictRuleEffectTest(unittest.TestCase):
    """kai final: violations that work's rule files hide on the work board (against the original's) fail it."""

    def test_hidden_violations_fail_while_skipped_or_clean_comparisons_pass(self):
        base = {"source_unchanged": True, "erc_work": {"by_severity": {}},
                "rule_changes_vs_original": {"relaxed": [], "changed": [".kicad_dru custom rule quiet added"]}}
        v = report.final_verdict({**base, "rule_effect_vs_original": {"relaxed": ["rule change hides hole_clearance ×1"]}})
        self.assertEqual((v["status"], v["reasons"]), ("FAIL", [
            "rule change hides hole_clearance ×1 on the work board (vs the original's rule files and clearance settings)"]))
        for effect in ({"skipped": "the rule files are identical", "relaxed": []}, {"relaxed": [], "hidden_by_type": {}},
                       None):
            with self.subTest(effect=effect):
                self.assertEqual(report.final_verdict({**base, "rule_effect_vs_original": effect})["status"], "PASS")


# --------------------------------------------------------------------------
# candidate paths: never trust "dir"/"pcb" in candidate.json
# --------------------------------------------------------------------------

class FinalNetlistDiffTest(unittest.TestCase):
    def test_a_pin_number_on_several_nets_keeps_each_of_them(self):
        run_dir = temp_run(self)

        def pins(*nets):
            return {"components": [], "nets": [{"name": n, "nodes": [{"ref": "J1", "pin": p}]} for n, p in nets]}

        def changed(old, new):
            for target, nl in (("original", old), ("work", new)):
                core.write_json(run_dir / f"reports/netlist-{target}.parsed.json", nl)
            return report._netlist_diff(Run(run_dir))["pins_changed"]
        before = pins(("A", "MP"), ("GND", "MP"), ("X", "1"))
        self.assertEqual(changed(before, pins(("GND", "MP"), ("X", "1"), ("A", "MP"))), {})
        self.assertEqual(changed(before, pins(("B", "MP"), ("GND", "MP"), ("Y", "1"))),
                         {"J1.1": ["X", "Y"], "J1.MP": [["A", "GND"], ["B", "GND"]]})


class CandidatePathsTest(unittest.TestCase):
    CID = "001-freerouting-full"

    def setUp(self):
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "work-board", "work/proj/p.kicad_pro": "{}",
                                       "work/proj/libs/x.kicad_sym": "lib",
                                       f"candidates/{self.CID}/project/proj/p.kicad_pcb": "routed",
                                       f"candidates/{self.CID}/project/proj/p.kicad_pro": "old-pro",
                                       f"candidates/{self.CID}/_route/base-facts.json": json.dumps(facts())})
        self.victim = self.run_dir.parent / "victim"
        (self.victim / "project").mkdir(parents=True)
        (self.victim / "victim.kicad_pcb").write_text("victim")
        self.record = {"id": self.CID, "engine": "freerouting", "route": {"ok": True}, "ripup_nets": [],
                       "excluded_nets": [], "dir": str(self.victim), "pcb": str(self.victim / "victim.kicad_pcb")}
        self.write_record()
        self.evaluated = []
        stubs = {"evaluate_candidate": lambda run, d, pcb, pro, base, prot, rip:
                 self.evaluated.append((d, pcb)) or {"integrity": OK_INTEGRITY},
                 "critical_set": lambda run: set()}
        p = mock.patch.multiple(routing, **stubs)
        p.start()
        self.addCleanup(p.stop)

    def write_record(self):
        (self.run_dir / "candidates" / self.CID / "candidate.json").write_text(json.dumps(self.record))

    def victim_state(self):
        return {p.relative_to(self.victim).as_posix(): p.read_bytes() for p in self.victim.rglob("*") if p.is_file()}

    def reevaluate(self):
        with mock.patch.object(sys, "stdout", Captured()):
            routing.cmd_reevaluate(argparse.Namespace(run=str(self.run_dir), candidate=self.CID))

    def test_reevaluate_writes_only_inside_the_derived_candidate_folder(self):
        before = self.victim_state()
        self.reevaluate()
        cdir = self.run_dir / "candidates" / self.CID
        self.assertEqual(self.evaluated, [(cdir, cdir / "project/proj/p.kicad_pcb")])
        self.assertEqual((cdir / "project/proj/p.kicad_pcb").read_text(), "routed")  # the routed board is kept
        self.assertEqual((cdir / "project/proj/p.kicad_pro").read_text(), "{}")  # refreshed from work
        self.assertIn("reevaluated", json.loads((cdir / "candidate.json").read_text()))
        self.assertEqual(self.victim_state(), before)

    def test_record_id_not_matching_its_folder_is_refused(self):
        self.record["id"] = "002-freerouting-other"
        self.write_record()
        with mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.reevaluate()
        self.assertEqual(self.evaluated, [])

    def test_ids_that_leave_candidates_are_refused(self):
        for bad in ("..", ".", "../victim", "a/b", "a\\b", ""):
            with mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit, msg=bad):
                routing.candidate_paths(Run(self.run_dir), {"id": bad})

    def test_missing_board_in_the_folder_is_refused(self):
        (self.run_dir / "candidates" / self.CID / "project/proj/p.kicad_pcb").unlink()
        before = self.victim_state()
        with mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.reevaluate()
        self.assertEqual(self.victim_state(), before)

    @unittest.skipUnless(sys.platform == "win32", "junctions are Windows-only")
    def test_junction_inside_the_candidate_project_is_refused(self):
        import _winapi
        _winapi.CreateJunction(str(self.victim / "project"),
                               str(self.run_dir / "candidates" / self.CID / "project/proj/libs"))
        with mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.reevaluate()
        self.assertEqual(list((self.victim / "project").iterdir()), [])  # the mirror never wrote through it


# --------------------------------------------------------------------------
# KiCad-backed: synthetic boards through kicad_ops and kicad-cli
# --------------------------------------------------------------------------

NETS = {"": 0, "A": 1, "B": 2, "GND": 3}
FONT = "(effects (font (size 1 1) (thickness 0.15)))"


def uid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012x}"


def kboard(*items, cutout=True) -> str:
    """A two-layer board 40 x 30 mm (KiCad 8 file format, which KiCad 10 reads) with a round cutout of
    r 2 mm at (30, 22)."""
    layers = ('(0 "F.Cu" signal) (31 "B.Cu" signal) (34 "B.Paste" user) (35 "F.Paste" user) '
              '(36 "B.SilkS" user "B.Silkscreen") (37 "F.SilkS" user "F.Silkscreen") (38 "B.Mask" user) '
              '(39 "F.Mask" user) (44 "Edge.Cuts" user) (46 "B.CrtYd" user "B.Courtyard") '
              '(47 "F.CrtYd" user "F.Courtyard") (48 "B.Fab" user) (49 "F.Fab" user)')
    stroke = '(stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")'
    edge = f'(gr_rect (start 0 0) (end 40 30) {stroke} (uuid "{uid(0xE1)}"))'
    if cutout:
        edge += f'(gr_circle (center 30 22) (end 32 22) {stroke} (uuid "{uid(0xE2)}"))'
    nets = "".join(f'(net {n} "{name}")' for name, n in NETS.items())
    return (f'(kicad_pcb (version 20240108) (generator "kai_test") (generator_version "8.0") '
            f'(general (thickness 1.6) (legacy_teardrops no)) (paper "A4") (layers {layers}) '
            f'(setup (pad_to_mask_clearance 0)) {nets} {edge} {" ".join(items)})\n')


def kseg(n, net, x1, y1, x2, y2, layer="F.Cu", w=0.2):
    return (f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "{layer}") (net {NETS[net]}) '
            f'(uuid "{uid(n)}"))')


def karc(n, net, s, m, e, layer="F.Cu", w=0.2):
    return (f'(arc (start {s[0]} {s[1]}) (mid {m[0]} {m[1]}) (end {e[0]} {e[1]}) (width {w}) (layer "{layer}") '
            f'(net {NETS[net]}) (uuid "{uid(n)}"))')


def kvia(n, net, x, y):
    return f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {NETS[net]}) (uuid "{uid(n)}"))'


def kzone(n, net, layer, rects):
    fills = "".join(f'(filled_polygon (layer "{layer}") '
                    f'(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1})))' for x0, y0, x1, y1 in rects)
    return (f'(zone (net {NETS[net]}) (net_name "{net}") (layer "{layer}") (uuid "{uid(n)}") (hatch edge 0.5) '
            f'(connect_pads (clearance 0.2)) (min_thickness 0.2) (filled_areas_thickness no) '
            f'(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) '
            f'(polygon (pts (xy -5 -5) (xy 45 -5) (xy 45 35) (xy -5 35))) {fills})')


def kfp(n, ref, x, y, rot=0, pads=(("1", 0.5, 0, "A"), ("2", -0.5, 0, "GND")), size=(0.6, 0.5)):
    base = 0x10000 + n * 16
    texts = (f'(property "Reference" "{ref}" (at 0 -1 {rot}) (layer "F.SilkS") (uuid "{uid(base + 1)}") {FONT})'
             f'(property "Value" "10k" (at 0 1 {rot}) (layer "F.Fab") (uuid "{uid(base + 2)}") {FONT})')
    pad = "".join(f'(pad "{num}" smd roundrect (at {px} {py} {rot}) (size {size[0]} {size[1]}) '
                  f'(layers "F.Cu" "F.Paste" "F.Mask") '
                  f'(roundrect_rratio 0.25) (net {NETS[net]} "{net}") (uuid "{uid(base + 8 + i)}"))'
                  for i, (num, px, py, net) in enumerate(pads))
    return f'(footprint "R:R_0402" (layer "F.Cu") (uuid "{uid(base)}") (at {x} {y} {rot}) {texts}{pad})'


def knpth(n, ref, x, y, d=3):
    base = 0x10000 + n * 16
    return (f'(footprint "H:NPTH" (layer "F.Cu") (uuid "{uid(base)}") (at {x} {y}) '
            f'(property "Reference" "{ref}" (at 0 -2.5 0) (layer "F.SilkS") (uuid "{uid(base + 1)}") {FONT})'
            f'(property "Value" "MX" (at 0 2.5 0) (layer "F.Fab") (uuid "{uid(base + 2)}") {FONT})'
            f'(pad "" np_thru_hole circle (at 0 0) (size {d} {d}) (drill {d}) (layers "*.Cu" "*.Mask") '
            f'(uuid "{uid(base + 8)}")))')


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadFactsContainmentTest(unittest.TestCase):
    """kicad_ops facts measures copper outside Edge.Cuts with KiCad's own geometry."""

    def test_outside_area_of_tracks_arcs_vias_and_zone_fills(self):
        with tempfile.TemporaryDirectory() as t:
            pcb = Path(t, "b.kicad_pcb")
            pcb.write_text(kboard(
                kseg(1, "A", 1, 1, 5, 1), kseg(2, "A", -2, 3, 5, 3),
                karc(3, "A", (1, 10), (-1.5, 12.5), (1, 15)), karc(4, "A", (5, 10), (2.5, 12.5), (5, 15)),
                kvia(5, "A", -1.85, 20), kvia(6, "B", 30, 22), kvia(7, "B", 0.4, 25),
                kzone(8, "GND", "F.Cu", [(-2, 26, 5, 28), (1, 18, 9, 22)]), kzone(9, "GND", "B.Cu", [(25, 17, 35, 27)]),
                kfp(1, "R1", 10, 10),
                # J1.1 sits half off the left edge (placement): a track of its net ending at its centre adds
                # no copper outside the board; the same track end anywhere else on the edge does
                kfp(2, "J1", 0, 6, pads=(("1", 0, 0, "A"),)), kseg(10, "A", 0, 6, 3, 6), kseg(11, "B", 0, 8, 3, 8),
                # a via inside the F.Cu pad J2.1, half off the edge: each copper layer is measured against that
                # layer's pads, so its B.Cu ring counts
                kfp(3, "J2", 0, 16.5, pads=(("1", 0, 0, "A"),), size=(1.2, 1.2)), kvia(12, "A", 0, 16.5)))
            f = board_facts(pcb, Path(t, "facts.json"))
        out = {x["id"][-3:]: x["outside_mm2"] for x in f["tracks"] + f["vias"]}
        self.assertTrue(f["has_board_outline"])
        self.assertEqual(out["001"], 0.0)  # inside
        self.assertAlmostEqual(out["002"], 2 * 0.2 + 3.1416 * 0.01 / 2, delta=0.01)  # 2 mm of it + round end
        self.assertGreater(out["003"], 0.4)  # its chord x=1 is inside, the arc bulges to x=-1.5
        self.assertEqual(out["004"], 0.0)
        self.assertAlmostEqual(out["005"], 3.1416 * 0.09, delta=0.01)  # via 1.85 mm off the board
        self.assertAlmostEqual(out["006"], 3.1416 * 0.09, delta=0.01)  # via in the cutout
        self.assertEqual(out["007"], 0.0)  # 0.1 mm from the edge, inside
        self.assertEqual(out["00a"], 0.0)  # its end beyond the edge lies on its own net's pad
        self.assertAlmostEqual(out["00b"], 3.1416 * 0.01 / 2, delta=0.002)  # its round end is off the board
        self.assertAlmostEqual(out["00c"], 3.1416 * 0.09 / 2, delta=0.01)  # F.Cu ring on J2.1, B.Cu ring half off
        arcs = [x for x in f["tracks"] if x["kind"] == "arc"]
        self.assertEqual(arcs[0]["mid"], [-1.5, 12.5])
        fills = {(z["id"][-3:], layer): v for z in f["zones"] for layer, v in z["fill"].items()}
        self.assertAlmostEqual(fills[("008", "F.Cu")]["outside_mm2"], 4.0, delta=0.05)  # 2 x 2 mm off the edge
        self.assertAlmostEqual(fills[("009", "B.Cu")]["outside_mm2"], 3.1416 * 4, delta=0.15)  # covers the cutout
        self.assertEqual(len({fills[("008", "F.Cu")]["sha1"], fills[("009", "B.Cu")]["sha1"]}), 2)
        r1 = f["footprints"][0]
        self.assertEqual((r1["id"], [p["id"] for p in r1["pads"]]), (uid(0x10010), [uid(0x10018), uid(0x10019)]))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadSesRestoreTest(unittest.TestCase):
    """import-ses puts every footprint back where the prepared board had it."""
    SES = """(session b.ses
  (base_design b.dsn)
  (placement
    (resolution um 10)
    (component "R:R_0402"
      (place R1 100003 -99998 front 0)
      (place R2 210000 -100000 back 180)
    )
  )
  (was_is
  )
  (routes
    (resolution um 10)
    (parser
      (host_cad "KiCad's Pcbnew")
      (host_version "10.0")
    )
    (library_out
    )
    (network_out
      (net A
        (wire
          (path F.Cu 2000
            105000 -100000
            195000 -100000
          )
        )
      )
    )
  )
)
"""

    def import_ses(self, folder, board, ses):
        src, session, dst = Path(folder, "prepared.kicad_pcb"), Path(folder, "b.ses"), Path(folder, "out.kicad_pcb")
        src.write_text(board, encoding="utf-8")
        session.write_text(ses, encoding="utf-8")
        rc, out, err, _ = core.run_cmd([core.KICAD_PY, core.OPS, "import-ses", "--board", src, "--ses", session,
                                        "--out", dst], timeout=300)
        self.assertEqual(rc, 0, err)
        rep = json.loads(next(ln for ln in reversed(out.splitlines()) if ln.startswith("{")))
        return rep, board_facts(src, Path(folder, "f0.json")), board_facts(dst, Path(folder, "f1.json"))

    def test_parts_that_share_a_uuid_return_to_their_own_places(self):
        one = kfp(1, "R1", 10, 10)
        with tempfile.TemporaryDirectory() as t:
            rep, before, after = self.import_ses(t, kboard(one, one.replace('"R1"', '"R2"').replace(
                "(at 10 10 0)", "(at 21 10 0)"), cutout=False), self.SES)
        self.assertEqual((rep["footprints_restored"], rep["footprints_not_restored"]), (2, []))
        places = [sorted((f["ref"], f["pos"], f["rot"], f["layer"]) for f in x["footprints"]) for x in (before, after)]
        self.assertEqual(places[0], [("R1", [10, 10], 0, "F.Cu"), ("R2", [21, 10], 0, "F.Cu")])
        self.assertEqual(places[1], places[0])

    def test_footprints_moved_rotated_or_flipped_by_the_session_are_restored(self):
        with tempfile.TemporaryDirectory() as t:
            rep, before, after = self.import_ses(
                t, kboard(kfp(1, "R1", 10, 10), kfp(2, "R2", 20, 10, 90), cutout=False), self.SES)
        self.assertEqual((rep["footprints_restored"], rep["footprints_flipped_back"]), (2, ["R2"]))
        self.assertAlmostEqual(rep["footprint_max_shift_mm"], 1.0, places=4)
        self.assertEqual(rep["footprints_not_restored"], [])
        def place(f):
            return [(x["id"], x["pos"], x["rot"], x["layer"], [(p["id"], p["pos"]) for p in x["pads"]])
                    for x in f["footprints"]]
        self.assertEqual(place(after), place(before))  # exactly, to the nm
        self.assertEqual([(t_["net"], t_["kind"]) for t_ in after["tracks"]], [("A", "segment")])  # the routed wire


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadCopiedPartsTest(unittest.TestCase):
    def test_saving_a_board_whose_parts_have_no_uuid_of_their_own_changes_nothing(self):
        def pair(*parts, uid=None):
            return [p if uid is None else re.sub(r'\(uuid "[^"]*"\)', uid, p) for p in parts]
        pads = (("2", -0.5, 0, "GND"), ("1", 0.5, 0, "A"), ("3", 0, 1, "B"))  # KiCad sorts them when it saves
        one = kfp(1, "REF**", 5, 10, pads=pads)
        boards = {"copied": pair(one, one.replace("(at 5 10 0)", "(at 25 10 0)")),
                  "no uuid": pair(one, kfp(2, "REF**", 25, 10, pads=pads), uid=""),
                  "nil": pair(one, kfp(2, "REF**", 25, 10, pads=pads), uid=f'(uuid "{boardmod._ZERO_UUID}")')}
        for name, parts in boards.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as t:
                src, dst, none = Path(t, "b.kicad_pcb"), Path(t, "saved.kicad_pcb"), Path(t, "none.json")
                src.write_text(kboard(*parts, cutout=False), encoding="utf-8")
                none.write_text("[]")
                rc, _, err, _ = core.run_cmd([core.KICAD_PY, core.OPS, "remove-items", "--board", src, "--uuids", none,
                                              "--protect", none, "--out", dst], timeout=300)
                self.assertEqual(rc, 0, err)
                old, new = board_facts(src, Path(t, "0.json")), board_facts(dst, Path(t, "1.json"))
                self.assertEqual(boardmod.integrity(old, new, set()), {"ok": True, "issues": []})
                self.assertFalse(any(edit.edit_changes(old, new)["footprints"].values()))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadGateTest(unittest.TestCase):
    """The whole gate with real facts, DRC and strict DRC: R1.1 and R2.1 (net A) are joined past an NPTH hole
    whose hole_clearance check the project ignores."""
    PRO = {"board": {"design_settings": {"rule_severities": {"hole_clearance": "ignore"},
                                         "rules": {"min_hole_clearance": 0.25}}},
           "meta": {"filename": "p.kicad_pro", "version": 3}}
    PARTS = (kfp(1, "R1", 9.5, 13.35), kfp(2, "R2", 30.5, 13.35, pads=(("1", -0.5, 0, "A"), ("2", 0.5, 0, "GND"))),
             knpth(3, "H1", 20, 15))
    ROUTES = {
        "hidden": [kseg(0x100, "A", 10, 13.35, 30, 13.35)],  # 0.05 mm from the hole edge
        "offboard": [kseg(0x101, "A", 10, 13.35, 10, 31), kseg(0x102, "A", 10, 31, 30, 31),
                     kseg(0x103, "A", 30, 31, 30, 13.35)],  # leaves the board, and crosses the cutout
        "clean": [kseg(0x105, "A", 10, 13.35, 10, 11), kseg(0x106, "A", 10, 11, 30, 11),
                  kseg(0x107, "A", 30, 11, 30, 13.35)],
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.runs = Path(cls.tmp.name)
        cls.run_dir = cls.runs / "20260101-000000-kicad"
        files = {"work/proj/p.kicad_pcb": kboard(*cls.PARTS), "work/proj/p.kicad_pro": json.dumps(cls.PRO)}
        for name, route in cls.ROUTES.items():
            files[f"candidates/{name}/project/proj/p.kicad_pcb"] = kboard(*cls.PARTS, *route)
            files[f"candidates/{name}/project/proj/p.kicad_pro"] = json.dumps(cls.PRO)
        for rel, text in files.items():
            (cls.run_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (cls.run_dir / rel).write_text(text, encoding="utf-8")
        (cls.run_dir / "run.json").write_text(json.dumps({"project_rel_dir": "proj", "project_name": "p",
                                                          "copied_dirs": ["proj"], "accepted": []}))
        with mock.patch.object(runmod, "RUNS", cls.runs):
            run = Run(cls.run_dir)
            cls.gates = {name: acceptance.acceptance_gate(
                run, run.reports / f"acceptance-{name}", targets=set(),
                cand_pcb=cls.run_dir / f"candidates/{name}/project/proj/p.kicad_pcb") for name in cls.ROUTES}
        core.set_active_run(None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_hidden_hole_clearance_on_new_copper_blocks(self):
        g = self.gates["hidden"]
        self.assertEqual(g["regressions"], [])  # the normal DRC does not see it
        self.assertEqual(len(g["blocking"]), 1)
        self.assertIn("strict DRC", g["blocking"][0])
        self.assertIn("hole_clearance", g["blocking"][0])
        self.assertIn("hole_clearance", g["diagnostics"]["strict_drc"]["raised"])

    def test_off_board_copper_blocks(self):
        g = self.gates["offboard"]
        self.assertTrue(any("copper outside the board outline" in b for b in g["blocking"]))
        outside = {o["id"][-3:] for o in g["diagnostics"]["containment"]["outside"]}
        self.assertEqual(outside, {"101", "102", "103"})
        self.assertTrue(any("copper_edge_clearance" in r for r in g["regressions"]))

    def test_clean_route_passes(self):
        g = self.gates["clean"]
        self.assertEqual((g["blocking"], g["regressions"]), ([], []))
        self.assertEqual(g["diagnostics"]["changed_copper"]["tracks"], 3)
        work = (self.run_dir / "work/proj/p.kicad_pro").read_text()
        self.assertEqual(json.loads(work), self.PRO)  # strict copies never touch the project


EDIT_PRO = {"board": {"design_settings": {"rule_severities": {"hole_clearance": "ignore", "hole_to_hole": "ignore"},
                                          "rules": {"min_hole_clearance": 0.25}}},
            "meta": {"filename": "p.kicad_pro", "version": 3}}
ON_A = "(condition \"A.NetName == 'A' || B.NetName == 'A'\")"
DRU_IGNORE = f'(version 1)\n(rule "quiet" (constraint hole_clearance (min 0.25mm)) (severity ignore) {ON_A})\n'
DRU_LOW_MIN = f'(version 1)\n(rule "close" (constraint clearance (min 0.05mm)) {ON_A})\n'
DRU_TIGHT = f'(version 1)\n(rule "wide" (constraint clearance (min 0.3mm)) {ON_A})\n'


def edit_pro(min_hole_clearance=0.25, severities=None) -> str:
    pro = copy.deepcopy(EDIT_PRO)
    pro["board"]["design_settings"]["rules"]["min_hole_clearance"] = min_hole_clearance
    pro["board"]["design_settings"]["rule_severities"].update(severities or {})
    return json.dumps(pro)


def edit_board(h1=(20, 15), s1=(10, 22), s2=(11.5, 22), h1_d=3, route=None) -> str:
    """Net A joins R1.1 and R2.1 0.05 mm past the NPTH H1 (hole_clearance, which EDIT_PRO ignores) and 0.1 mm from
    a net B track (clearance 0.2: an error); S1 and S2 are overlaid switch holes (hole_to_hole, ignored too).
    route: other net A tracks instead of that one."""
    return kboard(kfp(1, "R1", 9.5, 13.35), kfp(2, "R2", 30.5, 13.35, pads=(("1", -0.5, 0, "A"), ("2", 0.5, 0, "GND"))),
                  knpth(3, "H1", *h1, d=h1_d), knpth(4, "S1", *s1), knpth(5, "S2", *s2, d=1.7),
                  *(route or [kseg(0x100, "A", 10, 13.35, 30, 13.35)]), kseg(0x110, "B", 11, 13.65, 14, 13.65))


# net A re-routed by new tracks straight across H1's drill (hole_clearance 0 mm), clear of the net B track
ACROSS_H1 = [kseg(0x130, "A", 10, 13.35, 10, 15), kseg(0x131, "A", 10, 15, 30, 15), kseg(0x132, "A", 30, 15, 30, 13.35)]


def kicad_run(runs: Path, name: str, work: dict, original: dict) -> Path:
    """A run under `runs` whose work/ and original/ projects hold the given files (name -> text)."""
    run_dir = runs / name
    for tree, files in (("work", work), ("original", original)):
        for fname, text in files.items():
            (run_dir / tree / "proj").mkdir(parents=True, exist_ok=True)
            (run_dir / tree / "proj" / fname).write_text(text, encoding="utf-8")
    (run_dir / "run.json").write_text(json.dumps({"project_rel_dir": "proj", "project_name": "p",
                                                  "copied_dirs": ["proj"], "accepted": []}))
    return run_dir


def edit_copy_check(run_dir: Path, label: str, files: dict) -> dict:
    """kai edit --prepare, the copy's files replaced by `files` (name -> text), then --check."""
    edit.edit_prepare(Run(run_dir), label)
    for fname, text in files.items():
        (run_dir / "scratch/edit" / label / "proj" / fname).write_text(text, encoding="utf-8")
    return edit.edit_check(Run(run_dir), label)


def apply_edit(run_dir: Path, label: str):
    """kai edit --apply with the user's approval: (journal entry, or None when refused; stderr)."""
    err = io.StringIO()
    with mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(sys, "stderr", err):
        try:
            return edit.edit_apply(Run(run_dir), label, "approved by the user"), err.getvalue()
        except SystemExit:
            return None, err.getvalue()


def final_rule_checks(run_dir: Path) -> tuple:
    """kai final with ERC, netlists, the source check and the normal DRC stubbed (no schematic in these
    fixtures): only the rule checks against the original project are real. (exit code, final.json)"""
    drc = {"by_severity": {}, "by_type": {}, "excluded_by_type": {}, "unconnected_count": 0, "parity_count": 0, "ignored_checks": [],
           "parity": []}
    stubs = {"run_erc": lambda run, target, force=False: {"by_severity": {}, "settings": {"sha256": "s"}},
             "run_netlist": lambda *a, **k: None,
             "_netlist_diff": lambda run: {"pins_changed": {}, "components_changed": {}},
             "board_facts": lambda *a: facts(), "run_drc": lambda *a: drc, "integrity": lambda *a: OK_INTEGRITY,
             "critical_set": lambda run: set(),
             "compute_metrics": lambda *a: {"totals": {}, "netclass_width_violations": [], "per_net": {}},
             "verify_source": lambda run: {"source_unchanged": True}}
    with mock.patch.multiple(report, **stubs), mock.patch.object(sys, "stdout", Captured()):
        code = report.cmd_final(argparse.Namespace(run=str(run_dir)))
    return code, json.loads((run_dir / "reports/final.json").read_text(encoding="utf-8"))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadStrictDrcTest(unittest.TestCase):
    """strict_drc with real kicad-cli: null project sections count as empty, and every check KiCad still
    ignores in the strict run is reported as not raised."""

    def strict(self, pro_text):
        run_dir = temp_run(self, {"work/proj/p.kicad_pcb": edit_board(), "work/proj/p.kicad_pro": pro_text})
        run = Run(run_dir)
        return acceptance.strict_drc(run, run.tree("work"), run.project_files("work")["pcb"], "t", run.reports)

    def test_null_sections_count_as_empty(self):
        for text in ('{"board": null}', '{"board": {"design_settings": {"rule_severities": null}}}'):
            with self.subTest(text):
                res = self.strict(text)
                self.assertIn("track_not_centered_on_via", res["raised"])  # KiCad 10's own ignore, raised
                self.assertEqual(res["not_raised"], [])
                self.assertTrue({"hole_clearance", "hole_to_hole"} <= {v["type"] for v in res["violations"]})

    def test_a_check_kicad_still_ignores_is_not_raised(self):
        defaults = copy.deepcopy(acceptance.KICAD10_DEFAULTS)
        del defaults["drc_severities"]["track_not_centered_on_via"]  # as if kai did not know KiCad ignores it
        with mock.patch.object(acceptance, "KICAD10_DEFAULTS", defaults):
            res = self.strict("{}")
        self.assertNotIn("track_not_centered_on_via", res["raised"])
        self.assertEqual(res["not_raised"], ["track_not_centered_on_via"])


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadEditGateTest(unittest.TestCase):
    """edit --check / --apply with real KiCad on one work board (edit_board under EDIT_PRO, as in the original)."""
    COPIES = {"npth": {"p.kicad_pcb": edit_board(h1=(20, 14.4))},  # same KIIDs; its drill now cuts the track
              "drill": {"p.kicad_pcb": edit_board(h1_d=3.4)},  # same KIID and place, a larger drill into the track
              "switches": {"p.kicad_pcb": edit_board(s1=(15, 24), s2=(16.5, 24))},  # moved together
              "warn": {"p.kicad_pro": edit_pro(severities={"hole_clearance": "warning", "hole_to_hole": "warning"})},
              "ignore": {"p.kicad_dru": DRU_IGNORE}, "lowmin": {"p.kicad_dru": DRU_LOW_MIN},
              "tighten": {"p.kicad_pro": edit_pro(0.3), "p.kicad_dru": DRU_TIGHT}}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        runs = Path(cls.tmp.name)
        project = {"p.kicad_pcb": edit_board(), "p.kicad_pro": edit_pro()}
        try:
            with mock.patch.object(runmod, "RUNS", runs):
                cls.run_dir = kicad_run(runs, "20260101-000000-edits", project, project)
                cls.checks = {label: edit_copy_check(cls.run_dir, label, files) for label, files in cls.COPIES.items()}
                cls.refused = apply_edit(cls.run_dir, "ignore")
                cls.work_dru_after_refusal = (cls.run_dir / "work/proj/p.kicad_dru").exists()
                cls.tightened = apply_edit(cls.run_dir, "tighten")
        finally:
            core.set_active_run(None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def gate(self, label):
        return self.checks[label]["acceptance"]

    def test_an_npth_moved_into_a_track_is_blocked(self):
        g = self.gate("npth")
        self.assertEqual(len(g["blocking"]), 1)
        self.assertIn("strict DRC", g["blocking"][0])
        strict = g["diagnostics"]["strict_drc"]
        self.assertEqual([v["type"] for v in strict["new_blocking"]], ["hole_clearance"])
        known = [r for r in strict["breakdown"]["recheck"] if r["check"] == "hole_clearance"]
        self.assertTrue(known)
        for r in known:  # the numbers and items as real KiCad gives them
            self.assertEqual((r["effect"], len(r["measured_mm"])), ("worse", 2), r)
            self.assertIn(["moved"], list(r["changed"].values()))
        self.assertEqual(self.checks["npth"]["drc"]["regressions"], [])  # the project's own DRC does not see it

    def test_a_drill_enlarged_in_place_is_blocked(self):
        g = self.gate("drill")
        self.assertEqual(len(g["blocking"]), 1, g["blocking"])
        self.assertIn("strict DRC", g["blocking"][0])
        self.assertEqual([v["type"] for v in g["diagnostics"]["strict_drc"]["new_blocking"]], ["hole_clearance"])
        self.assertEqual(self.checks["drill"]["drc"]["regressions"], [])  # the project's own DRC does not see it

    def test_a_check_the_original_ignores_set_to_warning_is_only_a_change(self):
        g = self.gate("warn")
        self.assertEqual(g["blocking"], [])
        self.assertEqual((g["diagnostics"]["rules"]["relaxed"], g["diagnostics"]["rule_effect"]["hidden_by_type"]),
                         ([], {}))
        self.assertTrue(any("hole_clearance" in c for c in g["diagnostics"]["rules"]["changed"]))
        self.assertTrue({"hole_clearance", "hole_to_hole"} <= set(g["diagnostics"]["rule_effect"]["raised_in_both"]))
        self.assertTrue({"hole_clearance", "hole_to_hole"} <= set(g["diagnostics"]["strict_drc"]["raised"]))

    def test_overlaid_switches_moved_together_keep_their_old_violation(self):
        g = self.gate("switches")
        self.assertEqual(g["blocking"], [])
        self.assertEqual(g["diagnostics"]["strict_drc"]["new_by_type"], {})
        self.assertEqual([m["ref"] for m in self.checks["switches"]["pcb"]["footprints"]["moved"]], ["S1", "S2"])

    def test_a_custom_rule_that_ignores_a_check_is_refused(self):
        self.assertIn("rule change hides hole_clearance ×1", " ".join(self.gate("ignore")["blocking"]))
        entry, err = self.refused
        self.assertIsNone(entry)
        self.assertIn("project rules relaxed", err)
        self.assertFalse(self.work_dru_after_refusal)

    def test_a_custom_rule_with_a_lower_min_is_refused(self):
        self.assertIn("rule change hides clearance ×1", " ".join(self.gate("lowmin")["blocking"]))
        self.assertEqual(self.checks["lowmin"]["drc"]["regressions"], [])  # fewer errors for the normal DRC

    def test_tightened_rules_are_not_flagged_and_apply(self):
        g = self.gate("tighten")
        self.assertEqual(g["blocking"], [])
        self.assertEqual((g["diagnostics"]["rules"]["relaxed"], g["diagnostics"]["rule_effect"]["hidden_by_type"]),
                         ([], {}))
        self.assertTrue(any("min_hole_clearance" in c for c in g["diagnostics"]["rules"]["changed"]))
        entry, err = self.tightened
        self.assertIsNotNone(entry, err)
        self.assertEqual((self.run_dir / "work/proj/p.kicad_dru").read_text(encoding="utf-8"), DRU_TIGHT)


WARN_PRO = edit_pro(severities={"hole_clearance": "warning", "hole_to_hole": "warning"})


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadWarnedCheckTest(unittest.TestCase):
    """A check the original ignores stays in strict DRC after an edit sets it to warning, where the normal DRC
    only warns: one edit that does so and moves H1 into net A is refused; the warning alone applies and passes
    kai final; a later routing candidate whose new net A copper crosses H1's drill is then blocked (judged as
    accept and optimize judge it: work's rules, cand_root None)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        runs = Path(cls.tmp.name)
        cls.project = {"p.kicad_pcb": edit_board(), "p.kicad_pro": edit_pro()}
        try:
            with mock.patch.object(runmod, "RUNS", runs):
                cls.run_dir = kicad_run(runs, "20260101-000000-warned", cls.project, cls.project)
                cls.combined = edit_copy_check(cls.run_dir, "warnmove",
                                               {"p.kicad_pcb": edit_board(h1=(20, 14.4)), "p.kicad_pro": WARN_PRO})
                cls.combined_applied = apply_edit(cls.run_dir, "warnmove")
                cls.work_after_refusal = {n: (cls.run_dir / "work/proj" / n).read_text(encoding="utf-8")
                                          for n in cls.project}
                cls.warned = edit_copy_check(cls.run_dir, "warn", {"p.kicad_pro": WARN_PRO})
                cls.warn_applied = apply_edit(cls.run_dir, "warn")
                cand = cls.run_dir / "candidates/001-freerouting-across/project/proj/p.kicad_pcb"
                cand.parent.mkdir(parents=True)
                cand.write_text(edit_board(route=ACROSS_H1), encoding="utf-8")
                core.copy_file(cls.run_dir / "work/proj/p.kicad_pro", cand.with_suffix(".kicad_pro"))  # as routed
                run = Run(cls.run_dir)
                cls.later = acceptance.acceptance_gate(run, run.reports / "acceptance-001-freerouting-across",
                                                       cand_pcb=cand, targets={"A"})
                cls.final = final_rule_checks(cls.run_dir)
        finally:
            core.set_active_run(None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_the_warning_with_an_npth_moved_into_a_track_is_refused(self):
        g = self.combined["acceptance"]
        self.assertEqual(g["diagnostics"]["rules"]["relaxed"], [])  # the severity change alone relaxes nothing
        self.assertEqual(len(g["blocking"]), 1, g["blocking"])
        self.assertIn("strict DRC", g["blocking"][0])
        self.assertEqual({v["type"] for v in g["diagnostics"]["strict_drc"]["new_blocking"]}, {"hole_clearance"})
        self.assertIn("hole_clearance", g["diagnostics"]["strict_drc"]["raised"])
        entry, err = self.combined_applied
        self.assertIsNone(entry)
        self.assertIn("strict DRC", err)
        self.assertEqual(self.work_after_refusal, self.project)

    def test_the_warning_alone_applies_and_passes_final(self):
        self.assertEqual(self.warned["acceptance"]["blocking"], [])
        entry, err = self.warn_applied
        self.assertIsNotNone(entry, err)
        self.assertEqual((self.run_dir / "work/proj/p.kicad_pro").read_text(encoding="utf-8"), WARN_PRO)
        code, res = self.final
        self.assertEqual((code, res["verdict"]["status"], res["verdict"]["reasons"]), (0, "PASS", []))

    def test_a_later_candidate_with_a_hole_clearance_on_its_new_copper_is_blocked(self):
        g = self.later
        self.assertEqual(g["regressions"], [])  # work's rules only warn about it, before and after
        self.assertIn("hole_clearance", g["diagnostics"]["strict_drc"]["raised"])
        self.assertEqual(len(g["blocking"]), 1, g["blocking"])
        self.assertIn("strict DRC", g["blocking"][0])
        new = g["diagnostics"]["strict_drc"]["new_blocking"]
        self.assertEqual({v["type"] for v in new}, {"hole_clearance"})
        self.assertTrue(all(any(i["uuid"] == uid(0x131) for i in v["items"]) for v in new))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadRuleBaseTest(unittest.TestCase):
    """Rule files are judged against the original project's, by effect: kai final fails on work rule files that
    hide a violation and passes tightened ones, and an edit back to the original's rules is applied."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        runs = Path(cls.tmp.name)
        original = {"p.kicad_pcb": edit_board(), "p.kicad_pro": edit_pro()}
        try:
            with mock.patch.object(runmod, "RUNS", runs):
                hiding = kicad_run(runs, "20260101-000000-hiding", {**original, "p.kicad_dru": DRU_IGNORE}, original)
                cls.final_hiding = final_rule_checks(hiding)
                cls.tight = kicad_run(runs, "20260101-000001-tight",
                                      {**original, "p.kicad_pro": edit_pro(0.3), "p.kicad_dru": DRU_TIGHT}, original)
                cls.final_tight = final_rule_checks(cls.tight)
                warn = edit_pro(severities={"hole_clearance": "warning", "hole_to_hole": "warning"})
                cls.final_warn = final_rule_checks(kicad_run(runs, "20260101-000002-warn",
                                                             {**original, "p.kicad_pro": warn}, original))
                # an edit undoing an earlier tightening (apply never deletes work files: the copy empties the rules)
                cls.revert = edit_copy_check(cls.tight, "revert", {"p.kicad_pro": original["p.kicad_pro"],
                                                                   "p.kicad_dru": "(version 1)\n"})
                cls.reverted = apply_edit(cls.tight, "revert")
        finally:
            core.set_active_run(None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_work_rule_files_that_hide_a_violation_fail_final(self):
        code, res = self.final_hiding
        self.assertEqual((code, res["verdict"]["status"]), (1, "FAIL"))
        self.assertIn("rule change hides hole_clearance ×1 on the work board (vs the original's rule files and "
                      "clearance settings)", res["verdict"]["reasons"])
        self.assertEqual(res["rule_effect_vs_original"]["hidden_by_type"], {"hole_clearance": 1})

    def test_tightened_work_rules_pass_final(self):
        code, res = self.final_tight
        self.assertEqual((code, res["verdict"]["status"], res["verdict"]["reasons"]), (0, "PASS", []))
        self.assertEqual(res["rule_effect_vs_original"]["hidden_by_type"], {})

    def test_a_check_the_original_ignores_set_to_warning_passes_final(self):
        code, res = self.final_warn
        self.assertEqual((code, res["verdict"]["status"], res["verdict"]["reasons"]), (0, "PASS", []))
        self.assertTrue(any("hole_clearance" in n for n in res["verdict"]["notes"]))
        self.assertEqual(res["rule_effect_vs_original"]["hidden_by_type"], {})

    def test_reverting_an_earlier_tightening_is_not_refused(self):
        g = self.revert["acceptance"]
        self.assertEqual(g["blocking"], [])
        rules = g["diagnostics"]["rules"]
        self.assertEqual(rules["relaxed"], [])
        self.assertFalse([c for c in rules["changed"] if "min_hole_clearance" in c or "wide" in c], rules["changed"])
        self.assertEqual(g["diagnostics"]["rule_effect"]["hidden_by_type"], {})
        entry, err = self.reverted
        self.assertIsNotNone(entry, err)
        self.assertEqual((self.tight / "work/proj/p.kicad_pro").read_text(encoding="utf-8"), edit_pro())


THT = ('(footprint "C:THT" (layer "F.Cu") (uuid "{u}0") (at 30 8 30) {clearance}'
       '(property "Reference" "J5" (at 0 -2 0) (layer "F.SilkS") (uuid "{u}1") ' + FONT + ')'
       '(property "Value" "x" (at 0 2 0) (layer "F.Fab") (uuid "{u}2") ' + FONT + ')'
       '(pad "1" thru_hole oval (at 0 0 30) (size 1.7 1.2) (drill oval 1.0 0.6) (layers "*.Cu" "*.Mask") '
       '(net 1 "A") (clearance 0.05) (uuid "{u}3"))'
       '(pad "2" thru_hole circle (at 2.54 0 30) (size 1.7 1.7) (drill 1.0 (offset 0.1 0)) (layers "*.Cu" "*.Mask") '
       '(net 2 "B") (uuid "{u}4")))')


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadPadFactsTest(unittest.TestCase):
    """kicad_ops facts records its layout version, pad form (type, shape, size, drill, angle, geometry) and the
    clearance overrides of pads and footprints."""

    def test_pad_form_and_overrides(self):
        u = "00000000-0000-0000-0000-00000005000"  # + one digit per item
        with tempfile.TemporaryDirectory() as t:
            pcb = Path(t, "b.kicad_pcb")
            pcb.write_text(kboard(kfp(1, "R1", 10, 10), knpth(2, "H1", 20, 15),
                                  THT.format(u=u, clearance="(clearance 0.07) "), cutout=False))
            f = board_facts(pcb, Path(t, "facts.json"))
            pcb.write_text(kboard(kfp(1, "R1", 12, 11, rot=90), knpth(2, "H1", 20, 15, d=3.4),
                                  THT.format(u=u, clearance=""), cutout=False))
            moved = board_facts(pcb, Path(t, "facts2.json"))
        self.assertEqual(f["schema"], boardmod.FACTS_SCHEMA)
        form = ("type", "shape", "size", "drill", "drill_shape", "angle", "clearance")
        pads = {(x["ref"], p["number"]): p for x in f["footprints"] for p in x["pads"]}
        self.assertEqual([pads[("R1", "1")][k] for k in form], ["smd", "roundrect", [0.6, 0.5], None, None, 0.0, None])
        self.assertEqual([pads[("H1", "")][k] for k in form],
                         ["np_thru_hole", "circle", [3.0, 3.0], [3.0, 3.0], "circle", 0.0, None])
        self.assertEqual([pads[("J5", "1")][k] for k in form], ["thru_hole", "oval", [1.7, 1.2], [1.0, 0.6], "oval", 0.0,
                                                               0.05])
        self.assertEqual(pads[("J5", "2")]["clearance"], None)
        self.assertNotEqual(pads[("J5", "1")]["geometry"], pads[("J5", "2")]["geometry"])
        self.assertEqual({x["ref"]: x["clearance"] for x in f["footprints"]}, {"R1": None, "H1": None, "J5": 0.07})
        after = {(x["ref"], p["number"]): p for x in moved["footprints"] for p in x["pads"]}
        self.assertEqual(after[("R1", "1")]["geometry"], pads[("R1", "1")]["geometry"])  # moved and turned only
        self.assertNotEqual(after[("H1", "")]["geometry"], pads[("H1", "")]["geometry"])  # a larger drill
        self.assertEqual(moved["footprints"][2]["clearance"], None)

    def test_clearance_settings_and_set_clearances(self):
        """Schema 3 facts: zone clearance, net class clearances and board minimums (KiCad's defaults here); kicad_ops
        set-clearances sets overrides and zone clearances by KIID, keeps the stored fills, refuses unknown KIIDs."""
        with tempfile.TemporaryDirectory() as t:
            pcb, out, spec = Path(t, "b.kicad_pcb"), Path(t, "set.kicad_pcb"), Path(t, "spec.json")
            pcb.write_text(kboard(kfp(1, "R1", 10, 10), kzone(0x400, "GND", "B.Cu", [(2, 2, 20, 20)]), cutout=False))
            before = board_facts(pcb, Path(t, "f1.json"))
            spec.write_text(json.dumps({"pads": {uid(0x10019): 0.3}, "footprints": {uid(0x10010): 0.25},
                                        "zones": {uid(0x400): 0.5}}))
            cmd = [core.KICAD_PY, core.OPS, "set-clearances", "--board", pcb, "--spec", spec, "--out"]
            rc, _, err, _ = core.run_cmd(cmd + [out], timeout=300)
            after = board_facts(out, Path(t, "f2.json"))
            spec.write_text(json.dumps({"pads": {uid(0x999): None}}))
            bad_rc, _, bad_err, _ = core.run_cmd(cmd + [Path(t, "bad.kicad_pcb")], timeout=300)
        self.assertEqual(rc, 0, err)
        self.assertEqual((before["min_clearance"], before["min_hole_clearance"]), (0.0, 0.25))
        self.assertEqual([p["netclass_clearance"] for p in before["footprints"][0]["pads"]], [0.2, 0.2])
        z0, z1 = before["zones"][0], after["zones"][0]
        self.assertEqual((z0["clearance"], z0["netclass_clearance"], z1["clearance"]), (0.2, 0.2, 0.5))
        self.assertEqual(z1["fill"], z0["fill"])  # the stored fill kept: no refill
        self.assertEqual(after["footprints"][0]["clearance"], 0.25)
        self.assertEqual([p["clearance"] for p in after["footprints"][0]["pads"]], [None, 0.3])
        self.assertEqual(bad_rc, 2)
        self.assertIn("unknown_kiids", bad_err)


def pad_override_board(clearance=None, track_x=9.0) -> str:
    """R1.2 (GND, x 9.2..9.8; R1.1 0.4 mm beside it) and a 0.2 mm net B track at x `track_x` (9.0: 0.1 mm from the
    pad, a clearance error under the 0.2 mm net class unless R1.2 overrides it; 8.8: 0.3 mm)."""
    r1 = kfp(1, "R1", 10, 20)
    if clearance is not None:
        r1 = r1.replace('(net 3 "GND")', f'(net 3 "GND") (clearance {clearance})', 1)
    return kboard(r1, kseg(0x711, "B", track_x, 18, track_x, 22), cutout=False)


def zone_board() -> str:
    """A GND zone (clearance 0: the rules decide) around a ring of net B tracks with a 0.5 mm gap: under a 0.2 mm
    clearance no fill passes the gap, so the GND via V2 inside the ring stays unconnected."""
    zone = (f'(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "{uid(0x400)}") (hatch edge 0.5) '
            f'(connect_pads (clearance 0)) (min_thickness 0.2) (filled_areas_thickness no) '
            f'(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) '
            f'(polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29))))')
    ring = [kseg(0x410, "B", 17, 12, 23, 12), kseg(0x411, "B", 23, 12, 23, 18), kseg(0x412, "B", 23, 18, 17, 18),
            kseg(0x413, "B", 17, 18, 17, 15.35), kseg(0x414, "B", 17, 12, 17, 14.65)]
    return kboard(zone, *ring, kvia(0x420, "GND", 5, 15), kvia(0x421, "GND", 20, 15), cutout=False)


DRU_ZONE = ('(version 1)\n(rule "zone_close" (constraint clearance (min 0.1mm)) '
            '(condition "A.Type == \'Zone\' || B.Type == \'Zone\'"))\n')
PLAIN_PRO = json.dumps({"meta": {"filename": "p.kicad_pro", "version": 3}})


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadBoardRulesTest(unittest.TestCase):
    """Rule 3 beyond the rule files' text: a pad clearance override in the board file, and a .kicad_dru rule whose
    effect shows only once zones are refilled, are refused by edit --apply and fail kai final."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        runs = Path(cls.tmp.name)
        pad, zone = ({"p.kicad_pcb": pad_override_board(), "p.kicad_pro": PLAIN_PRO},
                     {"p.kicad_pcb": zone_board(), "p.kicad_pro": PLAIN_PRO})
        try:
            with mock.patch.object(runmod, "RUNS", runs):
                cls.pad_run = kicad_run(runs, "20260101-000000-pad", pad, pad)
                cls.pad_check = edit_copy_check(cls.pad_run, "close", {"p.kicad_pcb": pad_override_board(0.05)})
                cls.pad_apply = apply_edit(cls.pad_run, "close")
                cls.pad_final = final_rule_checks(kicad_run(runs, "20260101-000001-padfinal",
                                                            {**pad, "p.kicad_pcb": pad_override_board(0.05)}, pad))
                cls.zone_run = kicad_run(runs, "20260101-000002-zone", zone, zone)
                cls.zone_check = edit_copy_check(cls.zone_run, "zoneclose", {"p.kicad_dru": DRU_ZONE})
                cls.zone_apply = apply_edit(cls.zone_run, "zoneclose")
                cls.zone_final = final_rule_checks(kicad_run(runs, "20260101-000003-zonefinal",
                                                             {**zone, "p.kicad_dru": DRU_ZONE}, zone))
        finally:
            core.set_active_run(None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_a_pad_clearance_override_that_hides_an_error_is_refused(self):
        g = self.pad_check["acceptance"]
        reason = "clearance override added on pad R1.2: none -> 0.05 mm (board file)"
        self.assertIn(reason, " ".join(g["blocking"]))
        self.assertEqual(self.pad_check["drc"]["regressions"], [])  # the normal DRC only sees one error fewer
        self.assertLess(self.pad_check["drc"]["copy"]["errors"], self.pad_check["drc"]["work"]["errors"])
        entry, err = self.pad_apply
        self.assertIsNone(entry)
        self.assertIn(reason, err)
        self.assertEqual((self.pad_run / "work/proj/p.kicad_pcb").read_text(encoding="utf-8"), pad_override_board())

    def test_a_pad_clearance_override_fails_final(self):
        code, res = self.pad_final
        self.assertEqual((code, res["verdict"]["status"]), (1, "FAIL"))
        self.assertTrue(any(r.startswith("clearance override added on pad R1.2: none -> 0.05 mm")
                            for r in res["verdict"]["reasons"]), res["verdict"]["reasons"])

    def test_a_rule_that_only_changes_zone_fills_is_refused(self):
        g = self.zone_check["acceptance"]
        self.assertIn("clearance", g["diagnostics"]["rule_effect"]["hidden_by_type"])
        self.assertTrue(any("rule change hides clearance" in b for b in g["blocking"]), g["blocking"])
        entry, err = self.zone_apply
        self.assertIsNone(entry)
        self.assertIn("rule change hides clearance", err)
        self.assertFalse((self.zone_run / "work/proj/p.kicad_dru").exists())

    def test_a_rule_that_only_changes_zone_fills_fails_final(self):
        code, res = self.zone_final
        self.assertEqual((code, res["verdict"]["status"]), (1, "FAIL"))
        self.assertTrue(any(r.startswith("rule change hides clearance ×") for r in res["verdict"]["reasons"]),
                        res["verdict"]["reasons"])


def zone_clearance_board(clearance) -> str:
    """A GND zone of clearance `clearance` (no stored fill) over a net B track, and a GND via inside it."""
    zone = (f'(zone (net 3) (net_name "GND") (layer "F.Cu") (uuid "{uid(0x400)}") (hatch edge 0.5) '
            f'(connect_pads (clearance {clearance})) (min_thickness 0.2) (filled_areas_thickness no) '
            f'(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) '
            f'(polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29))))')
    return kboard(zone, kseg(0x410, "B", 10, 15, 30, 15), kvia(0x420, "GND", 5, 5), cutout=False)


DRU_GND = ('(version 1)\n(rule "gnd" (constraint clearance (min 0.05mm)) '
           '(condition "A.NetName == \'GND\' || B.NetName == \'GND\'"))\n')
R1_KIIDS = (0x10010, 0x10011, 0x10012, 0x10018, 0x10019)  # kfp(1, "R1", ...): footprint, texts, pads


def placed_again(board: str, *ns: int) -> str:
    """`board` with the items of KIIDs uid(n) deleted and placed again: the same, under new KIIDs (n + 0x20000)."""
    for n in ns:
        board = board.replace(uid(n), uid(n + 0x20000))
    return board


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadClearanceSettingsTest(unittest.TestCase):
    """Board file clearance settings against the original board (net class 0.2 mm): removing a pad override above
    the net class or lowering a zone clearance above it is refused by edit --apply and fails kai final; removing
    an override below the net class, or lowering a zone clearance below it, passes; with a custom clearance rule
    below the net class, removing such an override is judged by effect and refused where it hides an error."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        runs = Path(cls.tmp.name)

        def files(board, dru=None):
            return {"p.kicad_pcb": board, "p.kicad_pro": PLAIN_PRO, **({"p.kicad_dru": dru} if dru else {})}
        n = iter(range(100))

        def scenario(orig, edited, *, apply=True, final=True):
            """(edit --check report, edit --apply result or None, final result or None, run folder)"""
            run_dir = kicad_run(runs, f"20260101-0000{next(n):02d}-clear", orig, orig)
            check = edit_copy_check(run_dir, "clear", {"p.kicad_pcb": edited})
            applied = apply_edit(run_dir, "clear") if apply else None
            fin = (final_rule_checks(kicad_run(runs, f"20260101-0000{next(n):02d}-final",
                                               {**orig, "p.kicad_pcb": edited}, orig)) if final else None)
            return check, applied, fin, run_dir
        try:
            with mock.patch.object(runmod, "RUNS", runs):
                cls.pad_above = scenario(files(pad_override_board(0.5, 8.8)), pad_override_board(None, 8.8))
                cls.zone_above = scenario(files(zone_clearance_board(0.5)), zone_clearance_board(0.2))
                cls.pad_below = scenario(files(pad_override_board(0.1, 8.8)), pad_override_board(None, 8.8))
                cls.zone_below = scenario(files(zone_clearance_board(0.15)), zone_clearance_board(0.1), apply=False)
                cls.pad_custom = scenario(files(pad_override_board(0.1, 9.02), DRU_GND),
                                          pad_override_board(None, 9.02), apply=False, final=False)
                cls.pad_placed_again = scenario(files(pad_override_board(0.5, 8.8)),
                                                placed_again(pad_override_board(None, 8.8), *R1_KIIDS))
                cls.zone_redrawn = scenario(files(zone_clearance_board(0.5)),
                                            placed_again(zone_clearance_board(0.2), 0x400))
        finally:
            core.set_active_run(None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def assert_refused(self, case, setting: str, hides: str):
        check, (entry, err), (code, res), run_dir = case
        blocking = " ".join(check["acceptance"]["blocking"])
        for reason in (setting, hides):
            self.assertIn(reason, blocking)
            self.assertIn(reason, err)
            self.assertTrue(any(r.startswith(reason) for r in res["verdict"]["reasons"]), res["verdict"]["reasons"])
        self.assertIsNone(entry)
        self.assertEqual((code, res["verdict"]["status"]), (1, "FAIL"))
        return check

    def assert_passes(self, case):
        check, applied, (code, res), run_dir = case
        g = check["acceptance"]
        self.assertEqual(g["blocking"], [])
        self.assertEqual(g["diagnostics"]["rule_effect"]["hidden_by_type"], {})
        self.assertTrue(g["diagnostics"]["rule_effect"]["original_clearances_restored"])
        self.assertEqual((code, res["verdict"]["status"], res["verdict"]["reasons"]), (0, "PASS", []))
        if applied is not None:
            entry, err = applied
            self.assertIsNotNone(entry, err)
        return g

    def test_removing_a_pad_override_above_the_net_class_is_refused(self):
        check = self.assert_refused(self.pad_above, "clearance override removed on pad R1.2: 0.5 mm -> none; net "
                                                    "class clearance 0.2 mm", "clearance setting change hides clearance ×2")
        self.assertEqual(check["drc"]["regressions"], [])  # the normal DRC only sees two errors fewer
        self.assertEqual((self.pad_above[3] / "work/proj/p.kicad_pcb").read_text(encoding="utf-8"),
                         pad_override_board(0.5, 8.8))

    def test_lowering_a_zone_clearance_above_the_net_class_is_refused(self):
        self.assert_refused(self.zone_above, f"zone clearance lowered on zone {uid(0x400)} (GND, F.Cu): 0.5 mm -> "
                                             "0.2 mm; net class clearance 0.2 mm", "clearance setting change hides clearance ×")
        self.assertEqual((self.zone_above[3] / "work/proj/p.kicad_pcb").read_text(encoding="utf-8"),
                         zone_clearance_board(0.5))

    def test_removing_a_pad_override_below_the_net_class_passes(self):
        g = self.assert_passes(self.pad_below)
        self.assertEqual(g["diagnostics"]["rule_effect"]["local_overrides"]["changed"],
                         ["clearance override removed on pad R1.2: 0.1 mm -> none; net class clearance 0.2 mm, board "
                          "minimum hole clearance 0.25 mm (board file)"])
        self.assertEqual((self.pad_below[3] / "work/proj/p.kicad_pcb").read_text(encoding="utf-8"),
                         pad_override_board(None, 8.8))

    def test_lowering_a_zone_clearance_below_the_net_class_passes(self):
        g = self.assert_passes(self.zone_below)
        self.assertEqual(len(g["diagnostics"]["rule_effect"]["local_overrides"]["changed"]), 1)

    def test_a_footprint_placed_again_without_its_override_is_refused(self):
        self.assert_refused(self.pad_placed_again, "clearance override removed on pad R1.2: 0.5 mm -> none; net "
                                                   "class clearance 0.2 mm", "clearance setting change hides clearance ×2")
        self.assertEqual((self.pad_placed_again[3] / "work/proj/p.kicad_pcb").read_text(encoding="utf-8"),
                         pad_override_board(0.5, 8.8))

    def test_a_zone_redrawn_with_a_lower_clearance_is_refused(self):
        self.assert_refused(self.zone_redrawn, f"zone clearance lowered on zone {uid(0x20400)} (GND, F.Cu): 0.5 mm "
                                               "-> 0.2 mm; net class clearance 0.2 mm",
                            "clearance setting change hides clearance ×")
        self.assertEqual((self.zone_redrawn[3] / "work/proj/p.kicad_pcb").read_text(encoding="utf-8"),
                         zone_clearance_board(0.5))

    def test_a_custom_rule_below_the_net_class_leaves_the_removed_override_to_its_effect(self):
        check = self.pad_custom[0]
        effect = check["acceptance"]["diagnostics"]["rule_effect"]
        self.assertTrue(effect["local_overrides"]["changed"][0].endswith("judged by effect (board file)"))
        self.assertEqual(effect["local_overrides"]["relaxed"], [])
        self.assertEqual(effect["hidden_by_type"], {"clearance": 1})  # 0.08 mm: under 0.1, over the rule's 0.05
        self.assertIn("clearance setting change hides clearance ×1", " ".join(check["acceptance"]["blocking"]))


S1_PAD, S2_PAD, NIL = uid(0x10048), uid(0x10058), "00000000-0000-0000-0000-000000000000"


def exclusion_pro(keys, severities=None) -> str:
    return json.dumps({"board": {"design_settings": {"rule_severities": severities or {"hole_to_hole": "error"},
                                                     "drc_exclusions": [[k, "approved by the user"] for k in keys]}},
                       "meta": {"filename": "p.kicad_pro", "version": 3}})


def switch_key(x, y) -> str:
    """KiCad's exclusion key of the S1/S2 hole_to_hole violation: the marker sits on S1's hole."""
    return f"hole_to_hole|{round(x * 1e6)}|{round(y * 1e6)}|{S1_PAD}|{S2_PAD}"


def switch_board(s1, s2) -> str:
    return kboard(knpth(4, "S1", *s1), knpth(5, "S2", *s2, d=1.7), cutout=False)


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadExclusionTest(unittest.TestCase):
    """kai final with exclusions re-anchored after their items moved (KiCad matches exclusions by position): kept
    when the items moved as one rigid body or the violation has one item, hiding otherwise or when new."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        runs = Path(cls.tmp.name)
        switches = {"p.kicad_pcb": switch_board((10, 22), (11.5, 22)), "p.kicad_pro": exclusion_pro([switch_key(10, 22)])}
        dangling = {"p.kicad_pcb": kboard(kseg(0x300, "A", 10, 10, 20, 10), cutout=False),
                    "p.kicad_pro": exclusion_pro([f"track_dangling|{x}000000|10000000|{uid(0x300)}|{NIL}"
                                                  for x in (10, 20)], {"track_dangling": "error"})}
        cases = {
            "rigid": ({"p.kicad_pcb": switch_board((15, 24), (16.5, 24)),
                       "p.kicad_pro": exclusion_pro([switch_key(15, 24)])}, switches),
            "apart": ({"p.kicad_pcb": switch_board((15, 24), (16.5, 24.3)),
                       "p.kicad_pro": exclusion_pro([switch_key(15, 24)])}, switches),
            "new": ({**switches}, {**switches, "p.kicad_pro": exclusion_pro([])}),
            "single": ({"p.kicad_pcb": kboard(kseg(0x300, "A", 11, 10, 21, 10), cutout=False),
                        "p.kicad_pro": exclusion_pro([f"track_dangling|{x}000000|10000000|{uid(0x300)}|{NIL}"
                                                      for x in (11, 21)], {"track_dangling": "error"})}, dangling)}
        try:
            with mock.patch.object(runmod, "RUNS", runs):
                cls.finals = {name: final_rule_checks(kicad_run(runs, f"20260101-00000{i}-{name}", work, original))
                              for i, (name, (work, original)) in enumerate(cases.items())}
        finally:
            core.set_active_run(None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def verdict(self, name):
        code, res = self.finals[name]
        return code, res["verdict"]["status"], res["verdict"]["reasons"], res["rule_effect_vs_original"]

    def test_items_moved_as_one_body_with_a_re_anchored_exclusion_pass(self):
        for name in ("rigid", "single"):
            with self.subTest(name):
                code, status, reasons, effect = self.verdict(name)
                self.assertEqual((code, status, reasons), (0, "PASS", []))
                self.assertEqual(effect["hidden_by_type"], {})

    def test_items_moved_apart_with_a_re_anchored_exclusion_fail(self):
        code, status, reasons, effect = self.verdict("apart")
        self.assertEqual((code, status), (1, "FAIL"))
        self.assertEqual(effect["hidden_by_type"], {"hole_to_hole": 1})

    def test_a_new_exclusion_that_hides_an_error_fails(self):
        code, status, reasons, effect = self.verdict("new")
        self.assertEqual((code, status), (1, "FAIL"))
        self.assertEqual(effect["hidden_by_type"], {"hole_to_hole": 1})
        self.assertTrue(any("exclusion added" in r for r in reasons))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadExcludedGateTest(unittest.TestCase):
    """The gate on a board whose S1/S2 hole_to_hole violation (0.2 mm) is excluded. The marker sits on S1, so KiCad
    keeps the exclusion wherever S2 goes."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        runs = Path(cls.tmp.name)
        project = {"p.kicad_pcb": switch_board((10, 22), (12.55, 22)),
                   "p.kicad_pro": exclusion_pro([switch_key(10, 22)])}
        deeper = switch_board((10, 22), (10.9, 22))
        try:
            with mock.patch.object(runmod, "RUNS", runs):
                cls.run_dir = kicad_run(runs, "20260101-000000-excluded", project, project)
                cls.checks = {label: edit_copy_check(cls.run_dir, label, files) for label, files in (
                    ("deeper", {"p.kicad_pcb": deeper}),
                    ("together", {"p.kicad_pcb": switch_board((15, 24), (17.55, 24)),
                                  "p.kicad_pro": exclusion_pro([switch_key(15, 24)])}))}
                run = Run(cls.run_dir)
                cls.strict = edit.edit_check(run, "deeper", strict=True)["acceptance"]
                cand = cls.run_dir / "scratch/edit/deeper/proj/p.kicad_pcb"
                cls.routed = acceptance.acceptance_gate(run, run.reports / "routed", cand_pcb=cand, targets=set())
                cls.out = io.StringIO()
                with mock.patch.object(sys, "stdout", cls.out):
                    edit.print_edit_summary(run, cls.checks["deeper"])
                cls.applied, cls.err = apply_edit(cls.run_dir, "deeper")
        finally:
            core.set_active_run(None)

    def test_an_excluded_violation_made_worse_needs_approval_by_name(self):
        res = self.checks["deeper"]["acceptance"]
        self.assertEqual((res["blocking"], self.checks["deeper"]["drc"]["regressions"]), ([], []))
        (found,) = res["board_findings"]
        self.assertRegex(found, r"^excluded violation whose items or numbers changed: hole_to_hole: .*0\.0000 mm.*"
                                r"; before: .*0\.2000 mm")
        self.assertIn("EXCLUDED VIOLATION CHANGED (applying needs the user's explicit approval", self.out.getvalue())
        self.assertIn("[accepted changed violations under DRC exclusions: excluded violation whose items or numbers changed: "
                      "hole_to_hole", self.applied["reason"], self.err)
        self.assertEqual(self.checks["together"]["acceptance"]["board_findings"], [])

    def test_strict_and_routed_candidates_are_refused(self):
        self.assertTrue(any("excluded violation whose items or numbers changed: hole_to_hole" in b for b in self.strict["blocking"]))
        self.assertEqual(self.routed["board_findings"], [])
        self.assertEqual(len([b for b in self.routed["blocking"] if "excluded violation whose items" in b]), 1)


if __name__ == "__main__":
    unittest.main()
