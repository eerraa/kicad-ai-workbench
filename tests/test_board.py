"""Unit tests for kailib.board: net classes, metrics, copper identity, integrity, critical nets (no KiCad needed)."""
import copy
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import board, edit  # noqa: E402


def write_pro(dir_, classes, patterns=()):
    pro = Path(dir_, "p.kicad_pro")
    pro.write_text(json.dumps({"net_settings": {
        "classes": [{"name": n, "track_width": w} for n, w in classes.items()],
        "netclass_patterns": [{"pattern": p, "netclass": c} for p, c in patterns]}}), encoding="utf-8")
    return pro


class FactsSchemaTest(unittest.TestCase):
    """Stored facts of an older kicad_ops layout are made again from the board."""

    def test_kicad_ops_writes_the_schema_board_expects(self):
        ops = (Path(__file__).resolve().parent.parent / "src" / "kai" / "kicad_scripts" / "kicad_ops.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^FACTS_SCHEMA = (\d+)$", ops, re.MULTILINE), [str(board.FACTS_SCHEMA)])

    def test_old_or_unversioned_facts_are_made_again_and_current_ones_reused(self):
        made = []

        def fresh(pcb, out):
            made.append((Path(pcb).name, Path(out).name))
            data = {"schema": board.FACTS_SCHEMA, "tracks": [{"kind": "arc", "mid": [1, 2]}]}
            Path(out).write_text(json.dumps(data))
            return data
        with tempfile.TemporaryDirectory() as t, mock.patch.object(board, "board_facts", fresh):
            stored, pcb = Path(t, "facts.json"), Path(t, "b.kicad_pcb")
            for old in ({"tracks": [{"kind": "arc"}]}, {"schema": board.FACTS_SCHEMA - 1, "tracks": []}, None):
                with self.subTest(old=old):
                    made.clear()
                    if old is None:
                        stored.unlink(missing_ok=True)
                    else:
                        stored.write_text(json.dumps(old))
                    self.assertEqual(board.load_facts(stored, pcb)["tracks"], [{"kind": "arc", "mid": [1, 2]}])
                    self.assertEqual(made, [("b.kicad_pcb", "facts.json")])
            made.clear()
            self.assertEqual(board.load_facts(stored, pcb)["schema"], board.FACTS_SCHEMA)  # now current: reused
            self.assertEqual(made, [])
            board.load_facts(Path(t, "missing.json"), pcb, out=Path(t, "fresh.json"))
            self.assertEqual(made, [("b.kicad_pcb", "fresh.json")])


class NetclassTest(unittest.TestCase):
    def test_netclass_widths_reads_classes_and_patterns(self):
        with tempfile.TemporaryDirectory() as t:
            classes, patterns = board.netclass_widths(
                write_pro(t, {"Default": 0.2, "Power": 0.5}, [("+5V", "Power"), ("/USB_*", "USB")]))
        self.assertEqual({n: c["track_width"] for n, c in classes.items()}, {"Default": 0.2, "Power": 0.5})
        self.assertEqual(patterns, [("+5V", "Power"), ("/USB_*", "USB")])

    def test_netclass_widths_missing_file(self):
        self.assertEqual(board.netclass_widths(Path("does-not-exist.kicad_pro")), ({}, []))

    def test_glob_to_re(self):
        rx = board._glob_to_re("a.b*")
        self.assertTrue(rx.match("a.bcd"))
        self.assertTrue(rx.match("a.b"))
        self.assertFalse(rx.match("axb"))  # '.' is literal
        self.assertFalse(rx.match("xa.b"))  # anchored
        one = board._glob_to_re("?V")
        self.assertTrue(one.match("5V"))
        self.assertFalse(one.match("55V"))
        self.assertTrue(board._glob_to_re("(+)").match("(+)"))

    def test_netclass_of_first_match_and_bare_name(self):
        patterns = [("+5V", "Power"), ("/USB_*", "USB"), ("*", "Other")]
        self.assertEqual(board.netclass_of("/+5V", {}, patterns), "Power")  # leading '/' stripped
        self.assertEqual(board.netclass_of("/USB_DP", {}, patterns), "USB")
        self.assertEqual(board.netclass_of("VCC", {}, patterns), "Other")
        self.assertEqual(board.netclass_of("VCC", {}, patterns[:2]), "Default")


class ComputeMetricsTest(unittest.TestCase):
    FACTS = {
        "footprints": [{"ref": "R1", "pads": [{"net": "A", "pos": [0, 0]}, {"net": "GND", "pos": [10, 0]}]},
                       {"ref": "R2", "pads": [{"net": "A", "pos": [3, 4]}, {"net": "GND", "pos": [10, 5]},
                                              {"net": "", "pos": [0, 9]}]}],
        "tracks": [{"net": "A", "layer": "F.Cu", "length": 4.0, "width": 0.15},
                   {"net": "A", "layer": "B.Cu", "length": 3.0, "width": 0.25},
                   {"net": "GND", "layer": "B.Cu", "length": 6.0, "width": 0.5},
                   {"net": "", "layer": "F.Cu", "length": 2.0, "width": 0.2}],
        "vias": [{"net": "A"}, {"net": ""}],
        "zones": [{"net": "GND", "keepout": False}, {"net": "", "keepout": True}],
    }

    def test_per_net_totals_and_width_violations(self):
        with tempfile.TemporaryDirectory() as t:
            m = board.compute_metrics(self.FACTS, write_pro(t, {"Default": 0.2}))
        a, gnd = m["per_net"]["A"], m["per_net"]["GND"]
        self.assertEqual(a, {"length": 7.0, "segments": 2, "vias": 1, "layers": ["B.Cu", "F.Cu"], "pads": 2,
                             "mst": 5.0, "netclass": "Default", "zone_net": False, "detour": 1.4,
                             "min_width": 0.15})
        self.assertTrue(gnd["zone_net"])
        self.assertNotIn("detour", gnd)  # zone nets have no detour
        self.assertNotIn("min_width", gnd)
        self.assertEqual(m["totals"], {"track_length": 13.0, "segments": 3, "vias": 2,
                                       "per_layer_length": {"F.Cu": 4.0, "B.Cu": 9.0}, "routed_nets": 2,
                                       "mean_detour": 1.4, "max_detour": 1.4})
        self.assertEqual(m["preferred_width_deviations"],
                         [{"net": "A", "netclass": "Default", "class_width": 0.2, "min_width": 0.15}])

    def test_no_tracks(self):
        facts = dict(self.FACTS, tracks=[], vias=[])
        m = board.compute_metrics(facts, Path("does-not-exist.kicad_pro"))
        self.assertEqual((m["totals"]["track_length"], m["totals"]["mean_detour"], m["totals"]["routed_nets"]),
                         (0, None, 0))
        self.assertEqual(m["netclass_width_violations"], [])


def tr(net, start, end, layer="F.Cu", width=0.2):
    return {"net": net, "layer": layer, "start": list(start), "end": list(end), "width": width}


def fp(ref, pos=(0.0, 0.0), rot=0.0, pads=None):
    return {"ref": ref, "fpid": "R:R_0402", "layer": "F.Cu", "value": "10k", "pos": list(pos), "rot": rot,
            "pads": [{"number": n, "net": net} for n, net in (pads or {"1": "A", "2": "B"}).items()]}


BASE = {"footprints": [fp("R1"), fp("R2", (5.0, 0.0))],
        "tracks": [tr("A", (0, 0), (1, 0)), tr("B", (0, 1), (1, 1)), tr("P", (0, 2), (1, 2))],
        "vias": [{"net": "A", "pos": [1, 0]}],
        "zones": [{"net": "GND", "layers": ["B.Cu"], "keepout": False, "name": ""}],
        "nets": ["A", "B", "P", "GND"]}


class ArcNetsTest(unittest.TestCase):
    def test_nets_with_arc_tracks(self):
        facts = {"tracks": [dict(tr("A", (0, 0), (1, 0)), kind="arc", mid=[0.5, 0.2]),
                            dict(tr("B", (0, 1), (1, 1)), kind="segment"),
                            dict(tr("", (0, 2), (1, 2)), kind="arc", mid=[0.5, 2.2]), tr("C", (0, 3), (1, 3))]}
        self.assertEqual(board.arc_nets(facts), {"A"})


class CopperItemsTest(unittest.TestCase):
    def test_tracks_and_vias_by_net(self):
        facts = {"tracks": [tr("A", (0, 0), (1, 0)), tr("A", (0, 0), (1, 0))], "vias": [{"net": "A", "pos": [1, 0]}]}
        self.assertEqual(board.copper_items(facts),
                         {"A": {("F.Cu", (0, 0), (1, 0), 0.2), ("via", (1, 0))}})
        self.assertEqual(board.copper_items({"tracks": [], "vias": []}), {})
        arc = {"tracks": [dict(tr("A", (0, 0), (1, 0)), kind="arc", mid=[0.5, 0.2])], "vias": []}
        chord = {"tracks": [tr("A", (0, 0), (1, 0))], "vias": []}
        self.assertNotEqual(board.copper_items(arc), board.copper_items(chord))

    def test_a_via_of_another_size_drill_or_span_is_another_item_of_the_edit_report_only(self):
        via = {"net": "A", "pos": [1, 0], "width": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"]}
        base = {**BASE, "vias": [via]}
        for name, change in (("size", {"width": 0.5}), ("drill", {"drill": 0.2}), ("span", {"layers": ["F.Cu", "In1.Cu"]})):
            with self.subTest(name):
                cand = {**base, "vias": [{**via, **change}]}
                self.assertEqual(edit.edit_changes(base, cand)["copper"], {"A": {"added": 1, "removed": 1}})
                self.assertEqual(board.copper_items(base), board.copper_items(cand))
                self.assertTrue(board.integrity(base, cand, {"A"})["ok"])  # a router's vias are matched by place


class IntegrityTest(unittest.TestCase):
    def cand(self):
        return copy.deepcopy(BASE)

    def types(self, res):
        return [i["type"] for i in res["issues"]]

    def test_identical_and_added_copper_ok(self):
        c = self.cand()
        c["tracks"].append(tr("A", (1, 0), (2, 0)))
        c["footprints"][0]["rot"] = 360.0
        self.assertEqual(board.integrity(BASE, c, set()), {"ok": True, "issues": []})

    def test_placement_pad_zone_and_net_changes(self):
        c = self.cand()
        c["footprints"][0]["pos"] = [0.5, 0.0]
        c["footprints"][1]["pads"][1]["net"] = "C"
        c["footprints"][1]["value"] = "4k7"
        c["footprints"].append(fp("R3"))
        c["zones"][0]["layers"] = ["F.Cu"]
        c["nets"].append("C")
        res = board.integrity(BASE, c, set())
        self.assertFalse(res["ok"])
        self.assertEqual(self.types(res), ["footprint_set_changed", "footprint_moved", "footprint_value_changed",
                                           "pad_net_changed", "zones_changed", "net_set_changed"])
        self.assertEqual(res["issues"][3]["pads"], {"2": ["B", "C"]})
        self.assertEqual(res["issues"][0]["added"], ["R3"])

    def test_removed_copper_only_allowed_on_ripped_nets(self):
        c = self.cand()
        c["tracks"] = [t for t in c["tracks"] if t["net"] != "B"]
        c["vias"] = []
        res = board.integrity(BASE, c, set())
        self.assertEqual(res["issues"], [{"type": "existing_copper_removed", "nets": {"A": 1, "B": 1}}])
        self.assertEqual(board.integrity(BASE, c, set(), {"A", "B"}), {"ok": True, "issues": []})

    def test_protected_net_must_not_gain_copper(self):
        c = self.cand()
        c["tracks"].append(tr("P", (1, 2), (2, 2)))
        res = board.integrity(BASE, c, {"P"})
        self.assertEqual(res["issues"], [{"type": "protected_net_copper_changed", "net": "P"}])


def tab(uid, net, x=0.0, number="MP"):
    return {"id": uid, "number": number, "net": net, "pos": [x, 0.0]}


class PhysicalPadTest(unittest.TestCase):
    """Pads and footprints that share a number or a reference are compared one by one."""

    def compare(self, before, after):
        """The pad_net_changed entry of edit_changes and the integrity result for one footprint J1."""
        old, new = ({"footprints": [dict(fp("J1"), id="f1", pads=pads)], "tracks": [], "vias": [], "zones": [],
                     "nets": ["A", "B"]} for pads in (before, after))
        found = edit.edit_changes(old, new)["footprints"]["pad_net_changed"]
        res = board.integrity(old, new, set())
        self.assertEqual([{k: v for k, v in i.items() if k != "type"} for i in res["issues"]], found)
        self.assertEqual(res["ok"], not found)
        return (found or [{"pads": {}}])[0], self.types(res)

    def types(self, res):
        return [i["type"] for i in res["issues"]]

    def test_each_pad_of_a_repeated_number_is_named(self):
        base = [tab("t1", "A"), tab("t2", "A", 5), tab("p1", "A", 9, "1")]
        for changed, name in ((0, "MP [t1]"), (1, "MP [t2]"), (2, "1")):
            with self.subTest(name):
                after = copy.deepcopy(base)
                after[changed]["net"] = "B"
                for pads in (after, after[::-1]):
                    self.assertEqual(self.compare(base, pads), ({"ref": "J1", "pads": {name: ["A", "B"]}},
                                                                ["pad_net_changed"]))

    def test_added_removed_exchanged_and_unnumbered_pads(self):
        one, two = tab("t1", "A"), tab("t2", "B", 5)
        cases = {"removed": ([one, two], [one], {"MP [t2]": ["B", None]}),
                 "added": ([one], [one, two], {"MP [t2]": [None, "B"]}),
                 "exchanged": ([one, two], [dict(one, net="B"), dict(two, net="A")],
                               {"MP [t1]": ["A", "B"], "MP [t2]": ["B", "A"]}),
                 "unnumbered": ([tab("h1", "", 0, ""), tab("h2", "", 5, "")],
                                [tab("h2", "", 5, ""), tab("h1", "A", 0, "")], {"(unnumbered) [h1]": ["", "A"]}),
                 "one unnumbered": ([tab("h1", "", 0, "")], [tab("h1", "A", 0, "")],
                                    {"(unnumbered) [h1]": ["", "A"]})}
        for name, (before, after, pads) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.compare(before, after)[0], {"ref": "J1", "pads": pads})

    def test_a_pad_that_got_another_number_is_compared_with_itself(self):
        a, k = tab("p1", "A", 0, "1"), tab("p2", "GND", 5, "2")
        cases = {"number and net exchanged": ([dict(a, number="2", net="GND"), dict(k, number="1", net="A")], {},
                                              [("p1", ["1", "2"], ["A", "GND"]), ("p2", ["2", "1"], ["GND", "A"])]),
                 "number exchanged": ([dict(a, number="2"), dict(k, number="1")], {},
                                      [("p1", ["1", "2"], ["A", "A"]), ("p2", ["2", "1"], ["GND", "GND"])]),
                 "one renumbered": ([dict(a, number="3"), k], {}, [("p1", ["1", "3"], ["A", "A"])]),
                 "in place of a removed pad": ([dict(a, number="2")], {"2 [p2]": ["GND", None]},
                                               [("p1", ["1", "2"], ["A", "A"])])}
        for name, (after, pads, renumbered) in cases.items():
            with self.subTest(name):
                for order in (after, after[::-1]):
                    found, types = self.compare([a, k], order)
                    self.assertEqual((found["pads"], types), (pads, ["pad_net_changed"]))
                    self.assertEqual([(r["id"], r["number"], r["net"]) for r in found["renumbered"]], renumbered)
                    self.assertNotIn("uncertain", found)

    def test_order_identical_duplicates_and_a_part_placed_again_are_no_change(self):
        one, two = tab("t1", "A"), tab("t2", "B", 5)
        for name, before, after in (("order", [one, two], [two, one]),
                                    ("identical", [tab("t1", "A"), tab("t2", "A")], [tab("t2", "A"), tab("t1", "A")]),
                                    ("new KIIDs", [one, two], [tab("n2", "B", 5), tab("n1", "A")]),
                                    ("new KIIDs elsewhere", [tab("t1", "A", 0, "1")], [tab("n1", "A", 7, "1")])):
            with self.subTest(name):
                self.assertEqual(self.compare(before, after), ({"pads": {}}, []))

    def test_pads_without_a_usable_kiid(self):
        def bare(net, x, uid=None):
            pad = tab(uid, net, x)
            if uid is None:
                del pad["id"]
            return pad
        nil = "00000000-0000-0000-0000-000000000000"
        for name, uid in (("missing", None), ("empty", ""), ("nil", nil), ("repeated", "t1")):
            with self.subTest(name):
                base = [bare("A", 0, uid), bare("B", 5, uid)]
                self.assertEqual(self.compare(base, base[::-1]), ({"pads": {}}, []))  # told apart by their places
                moved, types = self.compare(base, [bare("A", 1, uid), bare("B", 6, uid)])
                self.assertEqual((moved["pads"], types), ({}, ["pad_identity_uncertain"]))
                self.assertEqual([(u["pad"], u["old"], u["new"]) for u in moved["uncertain"]],
                                 [("MP", ["A", "B"], ["A", "B"])])
                changed, types = self.compare(base, [bare("A", 0, uid), bare("A", 5, uid)])
                self.assertEqual((changed["pads"], types), ({}, ["pad_net_changed"]))
                self.assertEqual([(u["old"], u["new"]) for u in changed["uncertain"]], [(["B"], ["A"])])
        old = [{"number": "MP", "net": net} for net in ("A", "B")]  # facts of an early kai: no KIID, no place
        self.assertEqual(self.compare(old, old[::-1])[1], ["pad_identity_uncertain"])
        self.assertEqual(self.compare([old[0]] * 2, [old[0]] * 2)[1], [])
        self.assertEqual(self.compare([old[0]], [dict(old[1], id="t1")])[0], {"ref": "J1", "pads": {"MP": ["A", "B"]}})

    def test_footprints_that_share_a_reference(self):
        def hole(uid, x):
            return dict(fp("H1", (x, 0.0), pads={"1": "A"}), id=uid)

        def compare(before, after):
            old, new = ({"footprints": fps, "tracks": [], "vias": [], "zones": [], "nets": ["A"]}
                        for fps in (before, after))
            return edit.edit_changes(old, new)["footprints"], board.integrity(old, new, set())
        base = [hole("h1", 0.0), hole("h2", 5.0)]
        found, res = compare(base, base[::-1])
        self.assertEqual((found["moved"], res), ([], {"ok": True, "issues": []}))
        found, res = compare(base, [hole("h1", 1.0), hole("h2", 5.0)])  # the first one: the last must not hide it
        self.assertEqual([(m["ref"], m["id"], m["after"]["pos"]) for m in found["moved"]], [("H1", "h1", [1.0, 0.0])])
        self.assertEqual([(i["type"], i["ref"], i["id"]) for i in res["issues"]], [("footprint_moved", "H1", "h1")])
        found, res = compare(base, base[1:])
        self.assertEqual((found["removed"], res["issues"][0]["removed"]), (["H1 [h1]"], ["H1 [h1]"]))
        found, res = compare(base, [*base, hole("h3", 9.0)])
        self.assertEqual((found["added"], res["issues"][0]["added"]), (["H1 [h3]"], ["H1 [h3]"]))
        twins = [hole("h1", 0.0), hole("h1", 5.0)]
        self.assertTrue(compare(twins, twins[::-1])[1]["ok"])
        found, res = compare(twins, [hole("h1", 0.0), hole("h1", 6.0)])  # which one moved is not known: not silent
        self.assertEqual((found["added"], found["removed"], res["ok"]), (["H1 [h1]"], ["H1 [h1]"], False))

    def test_copies_without_a_usable_kiid_are_told_apart_by_what_and_where_they_are(self):
        def part(uid, x, net="A", new="", **more):
            pads = [tab(uid and uid + new + n, m, x + i, n) for i, (n, m) in enumerate((("2", "B"), ("1", net)))]
            return dict(fp("REF**", (x, 0.0)), id=uid and uid + new, pads=pads, **more)

        def compare(before, after):
            old, new = ({"footprints": fps, "tracks": [], "vias": [], "zones": [], "nets": ["A", "B"]}
                        for fps in (before, after))
            found = {k: v for k, v in edit.edit_changes(old, new)["footprints"].items() if v}
            res = board.integrity(old, new, set())
            self.assertEqual(res["ok"], not found)
            return found, res["issues"]
        kinds = {"repeated": ("f", "f"), "nil": (board._ZERO_UUID,) * 2, "missing": (None, None), "new on each load": ("f", "g")}
        for name, ids in kinds.items():
            fresh = "'" if name == "new on each load" else ""

            def both(change=lambda parts: None):
                parts = [part(uid, x, new=fresh) for uid, x in zip(ids, (0.0, 9.0))]
                change(parts)
                return [{**p, "pads": p["pads"][::-1]} for p in parts[::-1]]  # as KiCad sorts them when it saves
            base = [part(uid, x) for uid, x in zip(ids, (0.0, 9.0))]
            with self.subTest(name):
                self.assertEqual(compare(base, both()), ({}, []))
                found, issues = compare(base, both(lambda parts: parts[0]["pads"][1].update(net="B")))
                (entry,), (issue,) = found.pop("pad_net_changed"), issues
                self.assertEqual((found, issue["type"], entry["pos"]), ({}, "pad_net_changed", [0.0, 0.0]))
                self.assertEqual(entry["pads"], {"1": ["A", "B"]})
                self.assertIn(" at (0,0).1: A -> B", edit._pad_net_lines([entry])[0])
                for change in ({"pos": [0.0, 1.0]}, {"value": "4k7"}, {"rot": 90.0}, {"layer": "B.Cu"}):
                    found, issues = compare(base, both(lambda parts: parts[0].update(change)))
                    self.assertEqual((sorted(found), [i["type"] for i in issues]),
                                     (["added", "removed"], ["footprint_set_changed"]), change)
                self.assertEqual(len(compare(base, [*both(), part("h", 0.0)])[0]["added"]), 1)  # one more at one place


def pad(number, net, pinfunction=""):
    return {"number": number, "net": net, "pinfunction": pinfunction}


class ClassifyNetsTest(unittest.TestCase):
    FACTS = {"footprints": [{"ref": "J1", "pads": [pad("2", "/USB_D+", "D+"), pad("5", "GND", "GND")]},
                            {"ref": "U1", "pads": [pad("3", "/N1", "XC1_3"), pad("4", "/LED", "PA4"),
                                                   pad("6", "+3V3", "VDD")]}],
             "zones": [{"net": "GND", "keepout": False}, {"net": "", "keepout": True}],
             "nets": ["/USB_D+", "GND", "/N1", "/LED", "+3V3", "unconnected-(U1-Pad9)", "/DEBUG_TX"]}

    def test_heuristic_proposal(self):
        by = board.classify_nets(self.FACTS)
        self.assertEqual(sorted(by), ["+3V3", "/N1", "/USB_D+", "GND"])
        self.assertEqual(by["/USB_D+"], {"categories": ["usb"], "evidence": ["name", "J1.2:D+"]})
        self.assertEqual(by["/N1"], {"categories": ["clock"], "evidence": ["U1.3:XC1_3"]})  # pin number stripped
        self.assertEqual(by["GND"]["categories"], ["zone"])
        self.assertEqual(by["+3V3"]["categories"], ["power"])
        self.assertEqual(by["+3V3"]["evidence"], ["name", "U1.6:VDD"])

    def test_profile_extra_rules_and_ignore(self):
        prof = {"critical": {"ignore_regex": "^/USB", "extra": [{"category": "debug", "net_regex": "DEBUG"},
                                                                 {"pin_regex": "^PA4$"}]}}
        by = board.classify_nets(self.FACTS, prof)
        self.assertNotIn("/USB_D+", by)
        self.assertEqual(by["/DEBUG_TX"], {"categories": ["debug"], "evidence": ["name"]})
        self.assertEqual(by["/LED"], {"categories": ["custom"], "evidence": ["U1.4:PA4"]})


if __name__ == "__main__":
    unittest.main()
