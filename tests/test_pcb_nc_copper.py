"""kai pcb nc-copper on a small synthetic board; lengths and areas are hand-derived."""
import json
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core  # noqa: E402
from kai.pcb_contract import ContractError  # noqa: E402
from kai.pcb_nc_copper import nc_copper  # noqa: E402
from kai.pcb_query import Budgets  # noqa: E402
from kai.pcb_render import check_highlight  # noqa: E402
from test_pcb_cli import TempRun, kai_pcb, write  # noqa: E402
from test_pcb_query import (R2, arc, footprint, geometry as synthetic, pad, rect, ring, seg, uid, via,  # noqa: E402
                            zone)

J1, H1, U1 = (uid(n) for n in (0x301, 0x302, 0x303))
TAB, TAB2, PIN = "unconnected-(J1-PadMP)", "unconnected-(J1-PadMP)_1", "unconnected-(U1-NC-Pad7)"


def board():
    """J1 with two 1 mm tabs at (5, 5) and (5, 10), H1 with a bare hole, U1 with pin 1 on SIG at (20, 5) and the
    unused pin 7 at (25, 5). SIG has a 3 mm track from pin 1."""
    g = synthetic()
    for key in ("tracks", "vias", "zones", "copper_graphics", "non_copper_pads"):
        g[key] = []
    g["nets"] = ["", "SIG", "GND", TAB, TAB2, PIN]
    g["footprints"] = [footprint(J1, "J1", (5, 7), "F", rect(3, 3, 7, 12)), footprint(H1, "H1", (40, 40), "F",
                       rect(38, 38, 42, 42)), footprint(U1, "U1", (22, 5), "F", rect(18, 3, 27, 7))]
    g["pads"] = [pad(1, J1, "MP", TAB, (5, 5), {"F.Cu": [rect(4.5, 4.5, 5.5, 5.5)]}),
                 pad(2, J1, "MP", TAB2, (5, 10), {"F.Cu": [rect(4.5, 9.5, 5.5, 10.5)]}),
                 pad(3, H1, "", "", (40, 40), {"F.Cu": [], "B.Cu": []}, kind="np_thru_hole",
                     drill={"shape": "circle", "pos": [40, 40], "size": [3, 3], "rotation": 0}),
                 pad(4, U1, "1", "SIG", (20, 5), {"F.Cu": [rect(19.5, 4.5, 20.5, 5.5)]}),
                 pad(5, U1, "7", PIN, (25, 5), {"F.Cu": [rect(24.5, 4.5, 25.5, 5.5)]})]
    g["tracks"] = [seg(50, (20, 5), (20, 8), "SIG")]
    return g


class NcCopperTest(unittest.TestCase):
    def data(self, g, **kw):
        result = nc_copper(g, fills="saved", **kw)
        self.assertTrue(result["ok"], result["errors"])
        return result["data"]

    def one(self, g):
        found, = self.data(g)["components"]
        return found

    def test_two_tabs_of_one_part_joined_by_a_track_are_the_typical_finding(self):
        g = board()
        g["tracks"].append(seg(60, (5, 5), (5, 10), TAB, width=0.5))
        data = self.data(g)
        found, = data["components"]
        self.assertEqual([(p["id"], p["ref"], p["number"], p["net"], p["layers"]) for p in found["pads"]],
                         [(uid(1), "J1", "MP", TAB, ["F.Cu"]), (uid(2), "J1", "MP", TAB2, ["F.Cu"])])
        self.assertEqual(found["tracks"], [{"id": uid(60), "kind": "segment", "net": TAB, "layer": "F.Cu",
                                            "start": [5, 5], "end": [5, 10], "width": 0.5, "length_mm": 5}])
        self.assertEqual((found["isolated"], found["joined_to"], found["layers"], found["nets"], found["track_mm"]),
                         (True, [], ["F.Cu"], [TAB, TAB2], 5))
        self.assertEqual((found["vias"], found["zones"], found["copper_graphics"]), ([], [], []))
        self.assertEqual(found["window"], [3.5, 3.5, 6.5, 11.5])  # the copper with 1 mm around it
        self.assertEqual(data["summary"], {"components": 1, "isolated": 1, "track_mm": 5, "vias": 0,
                                           "pads_without_extra_copper": 1, "artwork_only": 0})  # U1.7; H1 has no copper
        line, = data["listing"]
        for part in ("isolated", "J1.MP", uid(1), uid(2), uid(60), "5.0000 mm", "F.Cu"):
            self.assertIn(part, line)

    def test_pads_without_extra_copper_are_no_finding(self):
        g = board()  # two tabs apart, a bare hole, an unused pin and one land drawn as two overlapping pads
        g["pads"] += [pad(8, J1, "9", "", (15, 15), {"F.Cu": [rect(14, 14, 16, 16)]}),
                      pad(9, J1, "9", "", (16, 15), {"F.Cu": [rect(15, 14, 17, 16)]})]
        data = self.data(g)
        self.assertEqual((data["components"], data["listing"]), ([], ["no copper beyond the pads on a no-connect net "
                                                                      "or without a net"]))
        self.assertEqual(data["summary"]["pads_without_extra_copper"], 5)

    def test_copper_without_any_pad_is_followed_through_a_via(self):
        g = board()
        g["tracks"] += [seg(60, (10, 20), (13, 24), ""), arc(61, (14, 24), (13 + R2, 24 + R2), (13, 25), math.pi / 2,
                                                             net="", layer="B.Cu"),
                        seg(62, (13, 24), (14, 24), "", "B.Cu"), seg(63, (30, 30), (31, 30), "")]
        g["vias"] = [via(70, "", (13, 24))]
        data = self.data(g)
        found, other = sorted(data["components"], key=lambda c: -len(c["tracks"]))
        self.assertEqual(([t["id"] for t in found["tracks"]], [v["id"] for v in found["vias"]], found["pads"]),
                         ([uid(60), uid(61), uid(62)], [uid(70)], []))
        self.assertAlmostEqual(found["track_mm"], 5 + 1 + math.pi / 2)
        self.assertEqual((found["layers"], found["vias"][0]["layers"]), (["F.Cu", "B.Cu"], ["F.Cu", "B.Cu"]))
        self.assertEqual([t["id"] for t in other["tracks"]], [uid(63)])
        self.assertIn("no pad", data["listing"][0])

    def test_fills_count_in_the_selected_state_and_rule_areas_do_not(self):
        g = board()
        g["zones"] = [zone(80, "", ["F.Cu"], rect(24, 4, 30, 6), {"F.Cu": [rect(25, 4.6, 29, 5.4,
                                                                               holes=[ring(27, 4.8, 28, 5.2)])]}),
                      zone(81, "", ["F.Cu"], rect(0, 0, 50, 50), {}, rule_area=True),
                      zone(82, "", ["B.Cu"], rect(0, 0, 5, 5), {"B.Cu": []})]
        g["zones"][0]["fills"]["refilled"] = {"F.Cu": []}
        found = self.one(g)
        self.assertEqual(([p["id"] for p in found["pads"]], [z["id"] for z in found["zones"]]), ([uid(5)], [uid(80)]))
        self.assertAlmostEqual(found["zones"][0]["area_mm2"], 4 * 0.8 - 0.4)
        self.assertEqual(nc_copper(g, fills="refilled")["data"]["components"], [])

    def test_named_copper_belongs_to_the_component_only_while_it_reaches_no_pad_of_its_own(self):
        g = board()
        g["tracks"] += [seg(60, (25, 5), (25, 8), "GND"), seg(61, (25, 8), (27, 8), "GND")]
        found = self.one(g)  # a leftover GND track on the unused pin: nothing else of GND is there
        self.assertEqual((found["isolated"], found["nets"], [t["id"] for t in found["tracks"]], found["track_mm"]),
                         (True, ["GND", PIN], [uid(60), uid(61)], 5))
        g = board()
        g["tracks"].append(seg(60, (25, 5), (20, 7), PIN))  # an NC track that ends on the routed SIG track
        found = self.one(g)
        self.assertEqual((found["isolated"], found["nets"]), (False, [PIN]))
        self.assertEqual(found["joined_to"], [{"kind": "tracks", "id": uid(50), "net": "SIG", "layer": "F.Cu"}])
        self.assertIn("NOT isolated", self.data(g)["listing"][0])
        g["tracks"] = [seg(50, (20, 5), (20, 8), "SIG")]  # copper of a connected net alone is no finding
        self.assertEqual(self.data(g)["components"], [])

    def test_a_padless_stub_of_another_net_does_not_hide_the_connection(self):
        g = board()  # U1.7 - GND stub - X stub - end of the routed SIG track; neither GND nor X has a pad
        g["nets"].append("X")
        g["tracks"] += [seg(60, (25, 5), (25, 8), "GND"), seg(61, (25, 8), (22, 8), "GND"),
                        seg(62, (22, 8), (20, 8), "X"), seg(63, (22, 8), (22, 11), "X"),
                        seg(64, (30, 20), (33, 20), "X")]  # the last one is elsewhere
        found = self.one(g)
        self.assertEqual([t["id"] for t in found["tracks"]], [uid(60), uid(61), uid(62), uid(63)])
        self.assertEqual((found["isolated"], found["joined_to"]),
                         (False, [{"kind": "tracks", "id": uid(50), "net": "SIG", "layer": "F.Cu"}]))
        g["tracks"] = [t for t in g["tracks"] if t["id"] != uid(62)]
        found = self.one(g)
        self.assertEqual((found["isolated"], [t["id"] for t in found["tracks"]]), (True, [uid(60), uid(61), uid(63)]))

    def test_copper_artwork_counts_only_with_a_pad_or_connected_copper(self):
        g = board()
        logo = {"id": uid(90), "footprint": None, "kind": "text", "layer": "F.Cu", "net": "", "locked": False,
                "group": None, "polygons": [rect(30, 30, 31, 31), rect(32, 30, 33, 31)]}
        g["copper_graphics"] = [logo]
        data = self.data(g)
        self.assertEqual((data["components"], data["summary"]["artwork_only"]), ([], 2))
        self.assertIn("except 2 pieces of artwork", data["listing"][0])
        g["copper_graphics"] = [{**logo, "polygons": [rect(25, 5, 28, 5.2)]}]
        self.assertEqual([c["id"] for c in self.one(g)["copper_graphics"]], [uid(90)])
        g["pads"][4]["net"] = "GND"
        g["tracks"] = []
        g["copper_graphics"] = [{**logo, "polygons": [rect(20, 4.9, 25, 5.1)]}]  # a bridge between two connected pads
        found = self.one(g)
        self.assertEqual((found["isolated"], found["pads"], [(j["id"], j["net"]) for j in found["joined_to"]]),
                         (False, [], [(uid(4), "SIG"), (uid(5), "GND")]))

    def test_it_authorises_nothing_and_unfinished_input_is_no_clean_result(self):
        said = " ".join(self.data(board())["not_assessed"])
        self.assertIn("review only: nothing here authorises removing copper", said)
        self.assertIn("solder joint strength", said)
        g = board()
        g["unsupported"] = [{"id": None, "kind": "tracks", "reason": "unknown class"}]
        self.assertEqual(nc_copper(g, fills="saved")["completeness"], "incomplete")
        self.assertEqual(nc_copper(board(), fills="saved", budgets=Budgets(timeout_s=1e-9))["completeness"],
                         "timed_out")
        with self.assertRaises(ContractError):
            nc_copper(board(), fills=None)


class CommandTest(TempRun, unittest.TestCase):
    def test_the_command_prints_the_ids_and_writes_a_highlight(self):
        run = self.make_run()
        g = board()
        g["tracks"].append(seg(60, (5, 5), (5, 10), TAB))
        write(run, "scratch/g.json", g)
        work = run.project_files("work")["pcb"]
        before = core.sha256_file(work)
        code, out, err = kai_pcb("nc-copper", run.path, "--geometry", "scratch/g.json", "--fills", "saved")
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertEqual((summary["summary"]["isolated"], len(summary["listing"])), (1, 1))
        self.assertIn("authorises", " ".join(summary["not_assessed"]))
        drawn = check_highlight(json.loads(Path(summary["files"][0]).read_text(encoding="utf-8")))
        self.assertEqual(drawn["ids"], [uid(1), uid(2), uid(60)])
        self.assertEqual(drawn["labels"], ["NC copper 1"])
        code, out, err = kai_pcb("render", run.path, "--geometry", "scratch/g.json", "--formats", "svg",
                                 "--highlight", summary["files"][0], "--window", "3,3,8,12")
        self.assertEqual(code, 0, err)
        self.assertEqual(core.sha256_file(work), before)


if __name__ == "__main__":
    unittest.main()
