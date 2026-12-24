"""kai advisory's labels on a tiny synthetic geometry: each expected label is derived by hand from the shapes."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import advisory, core  # noqa: E402
from test_pcb_query import via as square_via  # noqa: E402
from test_pcb_query import TOL, footprint, geometry, pad, rect, ring, seg, uid, zone  # noqa: E402

A, B, C = uid(0x501), uid(0x502), uid(0x503)
L_SHAPE = {"outer": [[0, 0], [10, 0], [10, 2], [2, 2], [2, 10], [0, 10]], "holes": []}


def board(**kinds):
    empty = {k: [] for k in ("footprints", "pads", "non_copper_pads", "tracks", "vias", "zones", "copper_graphics")}
    return {**geometry(), **empty, **kinds}


def via(n, net, pos):
    """A via of 0.6 mm whose copper reaches 0.3 mm from its centre, along the axes."""
    (x, y), v = pos, square_via(n, net, pos)
    copper = [{"outer": [[x - 0.3, y], [x, y - 0.3], [x + 0.3, y], [x, y + 0.3]], "holes": []}]
    return {**v, "copper": dict.fromkeys(v["layers"], copper)}


def area(n, shape, *, name="RF", vias=True, parts=False, layers=("F.Cu",), owner=None):
    z = zone(n, "", layers, shape, {}, footprint=owner, rule_area=True)
    return {**z, "name": name, "rules": {**z["rules"], "vias": vias, "footprints": parts}}


def ko_via(x, y, name="RF"):
    return {"rule_id": "KO-001", "severity": "error", "keepout_name": name, "keepout_layers": ["F.Cu"],
            "via_x": x, "via_y": y}


def ko_part(ref, layers=("F.Cu",)):
    return {"rule_id": "KO-001", "severity": "error", "keepout_name": "RF", "keepout_layers": list(layers),
            "component": ref}


def pm(a="A", b="B"):
    return {"rule_id": "PM-001", "severity": "error", "component_a": a, "component_b": b, "layer": "F.Cu"}


def rt(net, *pads):
    return {"rule_id": "RT-001", "severity": "error", "net_name": net, "pads": list(pads)}


def judge(g, *findings, records=None, known=True, drc=None):
    return advisory.judge(g, [("pcb", f) for f in findings], records=records or {}, known_analyzer=known, drc=drc)


class Labels(unittest.TestCase):
    def label(self, g, finding, **kw):
        row, = judge(g, finding, **kw)["findings"]
        return row["label"]

    def test_a_via_is_judged_against_the_outline_and_not_its_bounding_box(self):
        shape = {**rect(20, 0, 30, 10), "holes": [ring(22, 2, 28, 8)]}
        for (x, y), expected in (((6, 6), "contradicted"), ((1, 1), "confirmed"), ((2.31, 6), "contradicted"),
                                 ((2.29, 6), "confirmed"), ((2.3, 6), "unresolved")):
            with self.subTest(x=x, y=y):
                self.assertEqual(self.label(board(vias=[via(1, "GND", (x, y))], zones=[area(2, L_SHAPE)]),
                                            ko_via(x, y)), expected)
        self.assertEqual(self.label(board(vias=[via(1, "GND", (25, 5))], zones=[area(2, shape)]), ko_via(25, 5)),
                         "contradicted")  # in a hole of the area
        inside = [via(1, "GND", (1, 1))]
        self.assertEqual(self.label(board(vias=inside, zones=[area(2, L_SHAPE, vias=False)]), ko_via(1, 1)),
                         "contradicted")
        self.assertEqual(self.label(board(vias=inside, zones=[area(2, L_SHAPE, layers=("In1.Cu",))]), ko_via(1, 1)),
                         "contradicted")

    def test_same_named_areas_and_missing_objects_do_not_settle_a_claim(self):
        g = board(vias=[via(1, "GND", (6, 6))], zones=[area(2, L_SHAPE), area(3, rect(5, 5, 7, 7))])
        self.assertEqual(self.label(g, ko_via(6, 6)), "unresolved")  # one of the two areas is violated
        g["zones"][1] = area(3, rect(8, 8, 9, 9))
        self.assertEqual(self.label(g, ko_via(6, 6)), "contradicted")
        for finding in (ko_via(7, 7), ko_via(6, 6, "other"), {"rule_id": "KO-001"}, ko_part("X9")):
            self.assertEqual(self.label(g, finding), "unresolved", finding)
        g["zones"][1]["name"] = ""
        self.assertEqual(self.label(g, ko_via(6, 6, "unnamed")), "contradicted")
        del g["zones"][0]["name"]  # geometry of an earlier kai
        self.assertEqual(self.label(g, ko_via(6, 6)), "unresolved")

    def test_a_component_in_an_area(self):
        def g(yard=rect(3, 3, 5, 5), **kw):
            return board(footprints=[footprint(A, "A", (4, 4), "F", yard)], zones=[area(2, rect(0, 0, 8, 8), **kw)])
        self.assertEqual(self.label(g(), ko_part("A")), "contradicted")  # the area permits footprints
        self.assertEqual(self.label(g(parts=True), ko_part("A")), "confirmed")
        self.assertEqual(self.label(g(parts=True, owner=A), ko_part("A")), "contradicted")
        self.assertEqual(self.label(g(rect(20, 20, 21, 21), parts=True), ko_part("A")), "unresolved")
        two = g()  # of two areas with one name, the layers tell which is meant
        two["zones"].append(area(3, rect(0, 0, 8, 8), parts=True, layers=("B.Cu",)))
        self.assertEqual(self.label(two, ko_part("A")), "contradicted")
        self.assertEqual(self.label(two, ko_part("A", ("In1.Cu",))), "unresolved")

    def test_the_whole_board_names_what_it_could_not_settle(self):
        def whole(*yard):
            part = {**footprint(A, "A", (4, 4), "F", None), "courtyards": {"F.CrtYd": [*yard]}}
            g = board(footprints=[part], zones=[area(2, rect(0, 0, 8, 8), parts=True)])
            return judge(g)["summary"]["whole_board"]
        self.assertEqual(whole(rect(8 - TOL, 0, 9, 1))["KO-001"],  # inside by half the margin
                         {"complete": True, "confirmed": 0, "within_margin": 1})
        self.assertEqual(whole(rect(20, 0, 21, 1))["KO-001"]["within_margin"], 0)
        self.assertNotIn("without_courtyard", whole(rect(7, 0, 9, 1))["PM-001"])
        self.assertEqual(whole()["PM-001"]["without_courtyard"], ["A"])

    def test_courtyards_are_compared_face_by_face(self):
        a = footprint(A, "A", (1, 1), "F", rect(0, 0, 2, 2))
        for side, yard, expected in (("F", rect(1, 1, 3, 3), "confirmed"), ("B", rect(1, 1, 3, 3), "contradicted"),
                                     ("F", rect(2.1, 0, 3, 2), "contradicted"), ("F", rect(2, 0, 3, 2), "unresolved")):
            with self.subTest(side=side, yard=yard):
                g = board(footprints=[a, footprint(B, "B", (2, 2), side, yard)])
                self.assertEqual(self.label(g, pm()), expected)
        g = board(footprints=[a, footprint(B, "B", (2, 2), "F", rect(1, 1, 3, 3))])
        witness = judge(g, pm())["findings"][0]["witness"]
        self.assertAlmostEqual(witness["overlap_mm2"]["F.CrtYd"], 1)
        self.assertEqual(witness["at"], [{"layer": "F.CrtYd", "bounds": [1, 1, 2, 2]}])
        self.assertEqual(self.label(board(footprints=[*g["footprints"], footprint(C, "B", (9, 9), "F",
                                                                                 rect(8, 8, 9, 9))]), pm()),
                         "unresolved")  # two parts share the reference

    def test_a_witness_says_where_the_gap_or_the_overlap_is(self):
        def at(g, finding):
            return judge(g, finding)["findings"][0]["witness"]["at"]
        far = board(footprints=[footprint(A, "A", (1, 1), "F", rect(0, 0, 2, 2)),
                                footprint(B, "B", (9, 9), "F", rect(5, 2, 9, 9))])
        self.assertEqual(at(far, pm()), [{"layer": "F.CrtYd", "nearest": [[2, 2], [5, 2]]}])
        out = board(vias=[via(1, "GND", (3, 6))], zones=[area(2, L_SHAPE)])
        self.assertEqual(at(out, ko_via(3, 6)), [{"nearest": [[2.7, 6], [2, 6]]}])  # from the via's copper
        self.assertEqual(at(board(vias=[via(1, "GND", (1, 1))], zones=[area(2, L_SHAPE)]), ko_via(1, 1)),
                         [{"bounds": [0.7, 0.7, 1.3, 1.3]}])
        part = board(footprints=[footprint(A, "A", (4, 4), "F", rect(7, 3, 9, 5))],
                     zones=[area(2, rect(0, 0, 8, 8), parts=True)])
        self.assertEqual(at(part, ko_part("A")), [{"layer": "F.CrtYd", "bounds": [7, 3, 8, 5]}])
        two = board(vias=[via(1, "GND", (6, 6))], zones=[area(2, L_SHAPE), area(3, rect(5, 5, 7, 7))])
        self.assertEqual(at(two, ko_via(6, 6)), [{"bounds": [5.7, 5.7, 6.3, 6.3]}])  # the area that is not clear
        net = board(footprints=[footprint(A, "A", (0, 0), "F", rect(-9, -9, 9, 9))],
                    pads=[pad(1, A, "1", "SIG", (0.5, 0.5), {"F.Cu": [rect(0, 0, 1, 1)]}),
                          pad(2, A, "2", "SIG", (3, 1), {"F.Cu": [rect(3, 0, 4, 1)]})])
        self.assertEqual(at(net, rt("SIG", "A.1", "A.2")), [{"bounds": [0, 0, 4, 1]}])

    def test_an_overlap_with_a_courtyard_on_both_faces_is_found_by_kai_alone(self):
        both = footprint(A, "A", (1, 1), "F", rect(0, 0, 2, 2))
        both["courtyards"]["B.CrtYd"] = [rect(0, 0, 2, 2)]
        got = judge(board(footprints=[both, footprint(B, "B", (2, 2), "B", rect(1, 1, 3, 3))]),
                    drc=[["courtyards_overlap", [A, B]]])
        self.assertEqual([(k["rule"], k["refs"], k["strict_drc"]) for k in got["kai_only"]],
                         [("PM-001", ["A", "B"], "reported")])
        self.assertEqual(got["summary"]["whole_board"]["PM-001"],
                         {"complete": True, "confirmed": 1, "within_margin": 0})

    def test_an_unrouted_net_of_one_pad_drawn_twice(self):
        def g(second, number="1", part=A, **kw):
            return board(footprints=[footprint(A, "A", (0, 0), "F", rect(-9, -9, 9, 9)),
                                     footprint(B, "B", (50, 50), "F", rect(49, 49, 51, 51))],
                         pads=[pad(1, A, "1", "SIG", (0.5, 0.5), {"F.Cu": [rect(0, 0, 1, 1)]}),
                               pad(2, part, number, "SIG", (1, 1), {"F.Cu": [second]})], **kw)
        touching, apart = rect(0.5, 0, 2, 1), rect(3, 0, 4, 1)
        self.assertEqual(self.label(g(touching), rt("SIG", "A.1", "A.1")), "contradicted")
        self.assertEqual(self.label(g(rect(1, 0, 2, 1)), rt("SIG", "A.1", "A.1")), "unresolved")
        self.assertEqual(self.label(g(apart), rt("SIG", "A.1", "A.1")), "confirmed")
        self.assertEqual(self.label(g(touching, "2"), rt("SIG", "A.1", "A.2")), "confirmed")
        self.assertEqual(self.label(g(apart, "1", B), rt("SIG", "A.1", "B.1")), "confirmed")
        self.assertEqual(self.label(g(touching), rt("SIG", "A.1", "A.7")), "unresolved")
        self.assertEqual(self.label(g(apart, tracks=[seg(5, (0, 0), (3, 0), "SIG")]), rt("SIG", "A.1", "A.1")),
                         "unresolved")
        self.assertEqual(judge(g(apart))["kai_only"][0]["rule"], "RT-001")
        paste = {**g(apart), "non_copper_pads": [
            {**pad(3, A, "1", "SIG", (9, 9), {}), "technical_layers": ["F.Paste"]}]}
        self.assertEqual(self.label(paste, rt("SIG", "A.1", "A.1", "A.1")), "unresolved")

    def test_what_kai_cannot_judge_is_never_closed(self):
        g = board(footprints=[footprint(A, "A", (1, 1), "F", rect(0, 0, 2, 2)),
                              footprint(B, "B", (9, 9), "F", rect(8, 8, 9, 9))])
        self.assertEqual(self.label(g, pm()), "contradicted")
        self.assertEqual(self.label(g, pm(), known=False), "unresolved")
        self.assertIsNone(judge(g, pm(), known=False)["summary"]["analyzer_lists"])
        self.assertEqual(self.label(g, {"rule_id": "PS-002", "severity": "warning"}), "open")
        self.assertEqual(self.label(g, {}), "open")
        row, = advisory.judge(g, [("cross", pm())], records={}, known_analyzer=True)["findings"]
        self.assertEqual(row["label"], "open")  # the rule names were read in the board analyzer only
        bad = {"id": uid(9), "kind": "courtyards", "reason": "open outline"}
        for records, label in (({uid(9): {"uuid": uid(9), "type": "fp_line", "footprint": {"uuid": A}}}, "unresolved"),
                               ({uid(9): {"uuid": uid(9), "type": "fp_line", "footprint": {"uuid": C}}},
                                "contradicted"), ({}, "unresolved")):  # laid at its part, or at every part
            got = judge({**g, "unsupported": [bad]}, pm(), records=records)
            self.assertEqual(got["findings"][0]["label"], label)
            self.assertFalse(got["summary"]["whole_board"]["PM-001"]["complete"])
        got = judge({**g, "unsupported": [dict(bad, kind="vias")]}, ko_via(1, 1), pm())
        self.assertEqual([r["label"] for r in got["findings"]], ["unresolved", "contradicted"])

    def test_strict_drc_against_a_contradiction_leaves_it_unresolved(self):
        g = board(vias=[via(1, "GND", (6, 6)), via(4, "GND", (1, 1))], zones=[area(2, L_SHAPE)])
        self.assertEqual(self.label(g, ko_via(6, 6), drc=[["items_not_allowed", [uid(1), uid(2)]]]), "unresolved")
        # another via's violation of the same area is no conflict
        self.assertEqual(self.label(g, ko_via(6, 6), drc=[["items_not_allowed", [uid(4), uid(2)]]]), "contradicted")
        self.assertEqual(self.label(g, ko_via(1, 1), drc=[]), "confirmed")
        self.assertIsNone(judge(g, ko_via(1, 1))["findings"][0]["strict_drc"])

    def test_every_finding_is_counted_once_and_list_caps_are_disclosed(self):
        g = board(vias=[via(1, "GND", (6, 6))], zones=[area(2, L_SHAPE)])
        got = judge(g, *[ko_via(6, 6)] * 50, {"rule_id": "PS-001", "severity": "warning"})["summary"]
        self.assertEqual((got["findings"], got["labels"]), (51, {"contradicted": 50, "open": 1}))
        self.assertEqual(got["open_by_severity"], {"warning": 1})
        self.assertEqual(got["analyzer_lists"]["KO-001"], {"emitted": 50, "cap": 50, "at_cap": True})
        self.assertEqual(got["analyzer_lists"]["PM-001"], {"emitted": 0, "cap": 50, "at_cap": False})


@unittest.skipUnless((core.HAPPY_SCRIPTS / "analyze_pcb.py").is_file(), "the pinned analyzer is not checked out")
class PinnedAnalyzer(unittest.TestCase):
    def test_the_rules_and_caps_were_read_in_the_pinned_analyzer(self):
        self.assertEqual(advisory.analyzer_digest(), advisory.ANALYZER_SHA256)


if __name__ == "__main__":
    unittest.main()
