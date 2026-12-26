"""kai pcb assembly on synthetic boards; expected distances and areas are hand-derived."""
import copy
import json
import math
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, library, pcb_assembly, pcb_io, pcb_paste, pcb_path  # noqa: E402
from kai.kicad_backend import BackendResult  # noqa: E402
from kai.pcb_assembly import LISTS, assembly, validate_section  # noqa: E402
from kai.pcb_contract import ContractError  # noqa: E402
from kai.pcb_snapshot import snapshot  # noqa: E402
from test_acceptance import FONT, kboard, kvia, uid  # noqa: E402
from test_pcb_cli import TempRun, kai_pcb, write  # noqa: E402
from test_pcb_query import geometry as synthetic, footprint, pad, rect, seg, via, zone  # noqa: E402

KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()
J1, C1, C2, H1, R1 = (uid(n) for n in (0x201, 0x202, 0x203, 0x204, 0x205))
NAMES = {J1: "L:USB", C1: "L:C", C2: "L:C", H1: "L:Post", R1: "L:R"}
EMPTY = dict.fromkeys(LISTS, [])


def drill(x, y, d):
    return {"shape": "circle", "pos": [x, y], "size": [d, d], "rotation": 0}


def plug(**change):
    """An overmold reaching from the edge (y = 40) outwards, 2 mm thick around the board surface."""
    return {"name": "usb", "ref": "J1", "side": "same", "polygon": [[-4, 3], [4, 3], [4, 9], [-4, 9]],
            "z_mm": [-1, 1], "clearance_mm": 0.5, "basis": "plug drawing", **change}


def heights(**values):
    """height_mm, or (height_mm, back_height_mm), per reference."""
    return [{"ref": ref, "basis": "datasheet", **dict(zip(("height_mm", "back_height_mm"), v if isinstance(v, tuple)
                                                          else (v,)))} for ref, v in values.items()]


class AssemblyRun(TempRun):
    def setUp(self):
        self.run = self.make_run()
        self.work = self.run.project_files("work")
        patch = mock.patch.object(library, "USER_CONFIG", self.outside / "no-kicad-config")
        patch.start()
        self.addCleanup(patch.stop)

    def board(self, extra=None, *, thickness="(thickness 1.6)"):
        """Outline 0..50 x 0..40; J1 at (25, 36), C1 and C2 on the front, H1 with a 3 mm hole, R1 on the back."""
        g = synthetic()
        g["outline"] = [rect(0, 0, 50, 40)]
        g["footprints"] = [footprint(J1, "J1", (25, 36), "F", rect(21, 33, 29, 39)),
                           footprint(C1, "C1", (32, 36), "F", rect(31, 35, 33, 37)),
                           footprint(C2, "C2", (10, 10), "F", rect(9, 9, 11, 11)),
                           footprint(H1, "H1", (40, 10), "F", rect(38, 8, 42, 12)),
                           footprint(R1, "R1", (10, 30), "B", rect(9, 29, 11, 31))]
        g["pads"] = [pad(1, J1, "1", "SIG", (25, 36), {"F.Cu": [rect(24.5, 35.5, 25.5, 36.5)]}),
                     pad(2, H1, "", "", (40, 10), {"F.Cu": [], "B.Cu": []}, kind="np_thru_hole",
                         drill=drill(40, 10, 3))]
        for key in ("tracks", "vias", "zones", "copper_graphics", "non_copper_pads"):
            g[key] = []
        parts = {u: '(model "kicad-embed://a.step")' for u in NAMES}
        parts.update(extra or {})
        text = "".join(f'(footprint "{NAMES[u]}" (layer "F.Cu") (uuid "{u}") {body})' for u, body in parts.items())
        self.work["pcb"].write_text(f'(kicad_pcb (version 20260206) (general {thickness}) {text} '
                                    '(embedded_files (file (name "a.step") (type model))))', encoding="utf-8")
        g["provenance"]["input_hashes"] = pcb_io.input_hashes(self.run, self.work["pcb"])
        return g

    def check(self, g, **lists):
        result = assembly(self.run, g, {**EMPTY, **lists}, fills="saved")
        return result, result["data"] or result["partial"]

    def envelope(self, g, kind="plugs", **lists):
        result, data = self.check(g, **{kind: lists.pop(kind, None) or [plug()]}, **lists)
        return result, data["envelopes"][0]


class EnvelopeTest(AssemblyRun, unittest.TestCase):
    def test_edge_distance_is_measured_to_the_board_only_below_the_surface(self):
        g = self.board()
        result, e = self.envelope(g)  # polygon y 39..45 around the board edge at y = 40: 8 x 1 mm on the board
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual((e["state"], e["edge"]["state"], e["edge"]["distance_mm"]), ("conflict", "conflict", 0))
        self.assertAlmostEqual(e["edge"]["overlap_mm2"], 8)
        self.assertAlmostEqual(e["outside_board_mm2"], 40)
        for y, state in ((4.4, "conflict"), (4.6, "clear")):  # 0.4 and 0.6 mm beyond the edge
            _, e = self.envelope(g, plugs=[plug(polygon=[[-4, y], [4, y], [4, 9], [-4, 9]])])
            self.assertEqual(e["edge"]["state"], state)
            self.assertAlmostEqual(e["edge"]["distance_mm"], y - 4)
        for z in ([0, 2], [-4, -1.6]):
            self.assertEqual(self.envelope(g, plugs=[plug(z_mm=z)])[1]["edge"]["state"], "not_reached")

    def test_a_drilled_hole_is_no_board_material(self):
        g = self.board()
        post = plug(polygon=[[14, -27], [16, -27], [16, -25], [14, -25]], z_mm=[-3, 0.1], clearance_mm=0.05)
        _, e = self.envelope(g, plugs=[post], heights=heights(H1=0))  # 2 x 2 mm in the 3 mm hole at (40, 10)
        self.assertEqual(e["edge"]["state"], "clear", e)
        self.assertAlmostEqual(e["edge"]["distance_mm"], 1.5 - math.sqrt(2), delta=0.002)

    def test_parts_need_a_height_and_then_give_a_true_distance(self):
        g = self.board()
        over = plug(polygon=[[4, -2], [9, -2], [9, 2], [4, 2]], z_mm=[1, 3])  # covers C1 (31..33, 35..37)
        result, e = self.envelope(g, plugs=[over])
        self.assertEqual((result["completeness"], result["data"], e["state"]), ("incomplete", None, "needs_input"))
        need, = result["partial"]["needs_input"]
        self.assertEqual((need["footprint"], need["field"], need["refs"]), ("L:C", "height_mm", ["C1"]))
        self.assertEqual([o["ref"] for o in e["obstacles"]], ["C1"])  # C2 far away needs no height
        for height, state in ((0.4, "clear"), (0.6, "conflict"), (0, "clear")):
            result, e = self.envelope(g, plugs=[over], heights=heights(C1=height))
            self.assertTrue(result["ok"], result["errors"])
            self.assertEqual(e["state"], state, height)
            self.assertEqual([o["distance_mm"] for o in e["obstacles"]], [1 - height] if height else [])
        beside = plug(polygon=[[8.3, -1], [9, -1], [9, 1], [8.3, 1]], z_mm=[1, 3])  # 0.3 beside, 0.4 above C1
        for clearance, state in ((0.49, "clear"), (0.51, "conflict")):
            _, e = self.envelope(g, plugs=[{**beside, "clearance_mm": clearance}], heights=heights(C1=0.6))
            self.assertEqual(e["state"], state)
            self.assertAlmostEqual(e["obstacles"][0]["distance_mm"], 0.5)

    def test_a_height_by_footprint_name_applies_and_the_reference_wins(self):
        g = self.board()
        over = plug(polygon=[[4, -2], [9, -2], [9, 2], [4, 2]], z_mm=[1, 3])
        by_name = {"footprint": "L:C", "height_mm": 2, "basis": "datasheet"}
        self.assertEqual(self.envelope(g, plugs=[over], heights=[by_name])[1]["state"], "conflict")
        self.assertEqual(self.envelope(g, plugs=[over], heights=[by_name, *heights(C1=0.1)])[1]["state"], "clear")

    def test_posts_and_leads_stand_on_the_other_surface(self):
        g = self.board()
        g["pads"].append(pad(3, R1, "1", "SIG", (10, 30), {"B.Cu": [rect(9.5, 29.5, 10.5, 30.5)]}))
        probe = plug(ref="R1", polygon=[[29, 19], [31, 19], [31, 21], [29, 21]], z_mm=[0, 5])  # B side, over H1's hole
        for given, state in ((heights(H1=9), "needs_input"), (heights(H1=(9, 1)), "conflict"),
                             (heights(H1=(9, 0)), "clear")):
            _, e = self.envelope(g, plugs=[probe], heights=given)
            self.assertEqual((e["face"], e["state"]), ("B", state))
        self.assertEqual(e["polygon"][0], [39, 11])  # y mirrored for a part on the back
        below = plug(polygon=[[-16, -7], [-14, -7], [-14, -5], [-16, -5]], z_mm=[-3, 1])  # J1's front, through to R1
        _, e = self.envelope(g, plugs=[below], heights=heights(R1=1))
        self.assertEqual([(o["ref"], o["face"], o["state"]) for o in e["obstacles"]], [("R1", "B", "conflict")])

    def test_a_probe_needs_a_pad_of_its_footprint_on_its_surface(self):
        g = self.board()
        tip = plug(name="swd", polygon=[[-1, -1], [1, -1], [1, 1], [-1, 1]], z_mm=[0, 5])
        self.assertEqual(self.envelope(g, "probes", probes=[tip])[1]["contacts"], ["1"])
        _, e = self.envelope(g, "probes", probes=[{**tip, "side": "opposite"}])
        self.assertEqual((e["contacts"], e["state"], e["face"]), ([], "conflict", "B"))

    def test_a_named_contact_that_the_probe_misses_is_a_conflict(self):
        g = self.board()
        g["pads"].append(pad(4, J1, "2", "GND", (28, 36), {"F.Cu": [rect(27.5, 35.5, 28.5, 36.5)]}))
        tip = plug(name="swd", polygon=[[-1, -1], [1, -1], [1, 1], [-1, 1]], z_mm=[0, 5])
        for contacts, missing, state in ((["1"], [], "clear"), (["1", "2", "9"], ["2", "9"], "conflict")):
            result, e = self.envelope(g, "probes", probes=[{**tip, "contacts": contacts}])
            self.assertEqual((e["contacts"], e["missing_contacts"], e["state"]), (["1"], missing, state))
        self.assertIn("intended contacts not under it: 2, 9", " ".join(result["data"]["listing"]))
        self.assertIsNone(self.envelope(g, "probes", probes=[tip])[1]["missing_contacts"])  # none named, none checked

    def test_a_probe_names_the_nearest_copper_of_another_net_on_its_face(self):
        g = self.board()
        tip = plug(name="swd", polygon=[[-1, -1], [1, -1], [1, 1], [-1, 1]], z_mm=[0, 5])

        def near():
            result, e = self.envelope(g, "probes", probes=[tip])
            self.assertEqual((result["ok"], e["state"]), (True, "clear"), result["errors"])  # information, no limit
            return e["foreign_copper"], result["data"]
        self.assertIsNone(near()[0])
        g["tracks"] += [seg(60, (20, 36), (30, 36), "SIG"), seg(61, (20, 35), (30, 35), "GND", layer="B.Cu"),
                        seg(62, (27, 30), (27, 40), "GND", width=0.4)]  # same net, other face, 27 - 0.2 - 25.5
        found, data = near()
        self.assertAlmostEqual(found.pop("distance_mm"), 1.3)
        self.assertEqual(found, {"contact": "1", "contact_net": "SIG", "kind": "tracks", "id": uid(62), "net": "GND",
                                 "ref": None})
        self.assertIn("solder mask not considered", " ".join(data["listing"]))
        self.assertTrue(any("solder mask" in line for line in data["not_assessed"]))
        for key, item, distance in (
                ("vias", via(63, "GND", (26.6, 36)), 0.8),
                ("pads", pad(64, J1, "2", "GND", (26, 36), {"F.Cu": [rect(26.2, 35.5, 26.8, 36.5)]}), 0.7),
                ("zones", zone(65, "GND", ["F.Cu"], rect(0, 0, 50, 40), {"F.Cu": [rect(20, 20, 30, 35)]}), 0.5)):
            g[key].append(item)
            found, _ = near()
            self.assertEqual((found["kind"], found["id"]), (key, item["id"]))
            self.assertAlmostEqual(found["distance_mm"], distance)
        g["unsupported"].append({"id": None, "kind": "tracks", "reason": "unknown class"})
        self.assertEqual(self.check(g, probes=[tip])[0]["completeness"], "incomplete")

    def test_the_spacing_of_the_contacts_does_not_hide_other_copper(self):
        g = self.board()
        g["pads"].append(pad(4, J1, "2", "GND", (25, 37.2), {"F.Cu": [rect(24.5, 36.7, 25.5, 37.7)]}))  # 0.2 from pad 1
        tip = plug(name="swd", polygon=[[-1, -1], [1, -1], [1, 2], [-1, 2]], z_mm=[0, 5])
        self.assertIsNone(self.envelope(g, "probes", probes=[tip])[1]["foreign_copper"])
        g["tracks"].append(seg(62, (27, 30), (27, 40), "GND", width=0.4))
        _, e = self.envelope(g, "probes", probes=[tip])
        self.assertEqual((e["contacts"], e["foreign_copper"]["id"]), (["1", "2"], uid(62)))
        self.assertAlmostEqual(e["foreign_copper"]["distance_mm"], 1.3)

    def test_plugs_over_tracks_are_named_as_not_assessed(self):
        _, data = self.check(self.board())
        self.assertTrue(any("plugs over tracks" in line for line in data["not_assessed"]))

    def test_missing_inputs_are_never_clear(self):
        g = self.board()
        result = assembly(self.run, g, None, fills="saved")
        self.assertEqual((result["completeness"], [e["path"] for e in result["errors"]]),
                         ("incomplete", ["/assembly/" + key for key in LISTS]))
        self.assertTrue(assembly(self.run, g, EMPTY, fills="saved")["ok"])
        result, e = self.envelope(g, plugs=[plug(ref="J9")])
        self.assertEqual((result["ok"], e["state"]), (False, "needs_input"))
        g["footprints"][2]["courtyards"] = {}  # C2: far from the plug, but nobody knows how far it reaches
        result, e = self.envelope(g, plugs=[plug(z_mm=[0, 2])])
        self.assertIn("C2", result["errors"][0]["reason"])
        self.assertEqual((e["edge"]["state"], e["state"]), ("not_reached", "needs_input"))
        self.assertTrue(self.envelope(g, heights=heights(C2=0))[0]["ok"])

    def test_a_part_without_pads_or_courtyard_does_not_break_the_distances(self):
        g = self.board()
        g["footprints"][1]["courtyards"] = {}  # C1, first in order: a logo has no region at all
        over = plug(polygon=[[4, -2], [9, -2], [9, 2], [4, 2]], z_mm=[1, 3])
        result, e = self.envelope(g, plugs=[over])
        self.assertEqual([err["path"] for err in result["errors"]], ["/assembly/courtyards"])
        self.assertEqual((e["obstacles"], e["nearest"]["ref"]), ([], "R1"))
        self.assertTrue(math.isfinite(e["nearest"]["distance_mm"]))

    def test_a_declared_back_height_without_an_extent_is_not_dropped(self):
        g = self.board()
        behind = plug(side="opposite", polygon=[[4, -2], [9, -2], [9, 2], [4, 2]], z_mm=[0, 5])  # behind C1
        result, _ = self.envelope(g, plugs=[behind], heights=heights(C1=(1, 3)))
        self.assertIn("C1", result["errors"][0]["reason"])
        self.assertTrue(self.envelope(g, plugs=[behind], heights=heights(C1=(1, 0)))[0]["ok"])
        g["footprints"][1]["courtyards"]["B.CrtYd"] = [rect(31, 35, 33, 37)]
        result, e = self.envelope(g, plugs=[behind], heights=heights(C1=(1, 3)))
        self.assertEqual((result["ok"], e["state"], e["obstacles"][-1]["face"]), (True, "conflict", "B"))

    def test_a_height_for_a_reference_that_is_not_on_the_board_is_named(self):
        result, _ = self.envelope(self.board(), heights=heights(C01=5, J1=1))
        self.assertEqual(len(result["warnings"]), 1)
        self.assertTrue(result["warnings"][0].endswith(": C01"))

    def test_dnp_parts_are_neither_obstacles_nor_checked_for_models(self):
        g = self.board({C1: "(attr smd dnp)"})
        over = plug(polygon=[[4, -2], [9, -2], [9, 2], [4, 2]], z_mm=[1, 3])
        result, data = self.check(g, plugs=[over])
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual((data["envelopes"][0]["state"], data["not_fitted"], data["models"]), ("clear", ["C1"], []))
        _, e = self.envelope(self.board({J1: "(attr smd dnp)"}))
        self.assertEqual(e["state"], "not_fitted")

    def test_height_limits_by_side_and_window(self):
        g = self.board()
        limit = {"name": "case", "side": "F", "polygon": None, "max_mm": 2, "basis": "case drawing"}
        result, data = self.check(g, height_limits=[limit], heights=heights(J1=3.2, C1=2, H1=0))
        self.assertEqual((data["height_limits"][0]["state"], result["ok"]), ("conflict", False))  # C2 is unknown
        self.assertEqual({o["ref"]: o["state"] for o in data["height_limits"][0]["obstacles"]},
                         {"J1": "conflict", "C2": "needs_input"})
        window = {**limit, "polygon": [[30, 34], [35, 34], [35, 38], [30, 38]]}
        result, data = self.check(g, height_limits=[window], heights=heights(C1=2))
        self.assertEqual((result["ok"], data["height_limits"][0]["state"]), (True, "clear"))
        off = {**limit, "polygon": [[-20, -20], [-10, -20], [-10, -10]]}
        result, data = self.check(g, height_limits=[off])
        self.assertEqual((result["ok"], data["height_limits"][0]["state"]), (False, "needs_input"))


class InputTest(AssemblyRun, unittest.TestCase):
    def test_section_structure_is_checked(self):
        validate_section({**EMPTY, "plugs": [plug()]})
        for bad in ({"plug": []}, {"plugs": [plug(z_mm=[1, 1])]}, {"plugs": [plug(clearance_mm=0)]},
                    {"plugs": [plug(polygon=[[0, 0], [1, 1], [1, 0], [0, 1]])]}, {"plugs": [plug(basis="")]},
                    {"plugs": [plug(), plug()]}, {"heights": heights(C1=-1)}, {"heights": [{"ref": "C1"}]},
                    {"plugs": [plug(contacts=["1"])]}, {"probes": [plug(contacts=[])]},
                    {"probes": [plug(contacts=["1", "1"])]}, {"exposed_pads": [{"ref": "J1"}]},
                    {"exposed_pads": [{"ref": "J1", "pad": "1"}] * 2},
                    {"power_loops": [{"name": "buck", "pads": [{"ref": "C1", "pad": "1"}] * 3}]}, []):
            with self.subTest(bad=bad), self.assertRaises(ContractError):
                validate_section(bad)

    def test_a_board_that_is_not_the_geometry_s_is_refused(self):
        g = self.board()
        self.work["pcb"].write_text(self.work["pcb"].read_text(encoding="utf-8") + "\n", encoding="utf-8")
        result, _ = self.check(g)
        self.assertEqual((result["completeness"], result["errors"][0]["reason"]), ("error", "stale input hash"))
        self.assertEqual(self.check(self.board(thickness=""))[0]["completeness"], "error")

    def test_every_model_state_is_named(self):
        (self.work["dir"] / "m.step").write_text("ISO-10303-21;", encoding="utf-8")
        (self.work["dir"] / "empty.step").write_text("", encoding="utf-8")
        source = self.outside / "source"
        (source / "lib").mkdir(parents=True)
        # POSIX needs the project directory for project/../lib to be traversable.
        (source / self.run.meta["project_rel_dir"]).mkdir(parents=True, exist_ok=True)
        (source / "lib" / "s.step").write_text("ISO-10303-21;", encoding="utf-8")
        self.run.meta["source_root"] = str(source)  # beside the project folder: not copied into the run
        cases = {'(model "${KIPRJMOD}/m.step")': "ok", '(model "${KIPRJMOD}/../lib/s.step")': "ok",
                 '(model "${KIPRJMOD}/gone.step")': "unresolved", '(model "${KIPRJMOD}/empty.step")': "unreadable",
                 '(model "${KAI_TEST_PRIVATE}/a.step")': "unchecked", "": "no_model",
                 '(model "${KIPRJMOD}/gone.step" (hide yes))': "hidden",
                 '(model "${KIPRJMOD}/m.step") (model "${KIPRJMOD}/gone.step")': "unresolved",
                 '(model "kicad-embed://b.step") (embedded_files (file (name "b.step")))': "ok"}
        for body, state in cases.items():
            with self.subTest(body=body), mock.patch.dict("os.environ", KAI_TEST_PRIVATE="secret-folder"):
                result, data = self.check(self.board({C1: body}))
                self.assertEqual([(m["ref"], m["state"]) for m in data["models"]],
                                 [] if state == "ok" else [("C1", state)])
                self.assertEqual(result["ok"], state != "unchecked")  # a found gap is a complete answer
                self.assertNotIn("secret-folder", json.dumps(result))

    def test_the_model_list_says_that_it_holds_exceptions_only(self):
        for body, listed in (('(model "kicad-embed://a.step")', []), ('(model "${KIPRJMOD}/gone.step")', ["C1"])):
            g = self.board({C1: body})
            result, data = self.check(g)
            self.assertEqual([m["ref"] for m in data["models"]], listed)
            scope = {"listed": "exceptions", "fitted": 5, "states": {"ok": 4, "unresolved": 1} if listed else {"ok": 5}}
            self.assertEqual((data["models_scope"], data["summary"]["models_scope"]), (scope, scope))
            head = f"3D models of 5 fitted footprints: {'4 ok, 1 unresolved' if listed else '5 ok'}; "
            self.assertIn(head + "only exceptions listed", data["listing"])
            self.assertNotIn("model_inventory", data)
            full = assembly(self.run, g, EMPTY, fills="saved", all_models=True)["data"]
            self.assertIn(head + "all listed", full["listing"])
            self.assertEqual((full["models"], full["models_scope"]), (data["models"], scope))
            self.assertEqual([(m["ref"], m["state"]) for m in full["model_inventory"]],
                             [(ref, "unresolved" if ref in listed else "ok") for ref in ("C1", "C2", "H1", "J1", "R1")])
            self.assertEqual(full["model_inventory"][0]["references"],
                             [{"model": body.split('"')[1], "visible": True}])
            self.assertTrue(any(line == "3D model of C2 (L:C): ok, kicad-embed://a.step" for line in full["listing"]))
            self.assertEqual(sum(line.startswith("3D model of C1") for line in full["listing"]), 1)

    @mock.patch.dict("os.environ", KAI_TEST_PRIVATE="private-folder")
    def test_a_model_that_was_not_checked_is_counted_by_its_state(self):
        g = self.board({C1: '(model "${KAI_TEST_PRIVATE}/a.step")', C2: '(model "${KIPRJMOD}/gone.step" (hide yes))',
                        J1: '(model "kicad-embed://a.step") (model "${KIPRJMOD}/gone.step" (hide yes))'})
        _, data = self.check(g)
        scope = {"listed": "exceptions", "fitted": 5, "states": {"ok": 3, "hidden": 1, "unchecked": 1}}
        self.assertEqual((data["models_scope"], data["summary"]["models_scope"]), (scope, scope))
        self.assertIn("3D models of 5 fitted footprints: 3 ok, 1 unchecked, 1 hidden; only exceptions listed",
                      data["listing"])
        full = assembly(self.run, g, EMPTY, fills="saved", all_models=True)["partial"]
        line = next(line for line in full["listing"] if line.startswith("3D model of J1"))
        self.assertTrue(line.endswith(": ok, kicad-embed://a.step; ${KIPRJMOD}/gone.step (hidden, not checked)"), line)

    @mock.patch.dict("os.environ", KAI_TEST_PRIVATE="private-folder")
    def test_a_missing_model_does_not_hide_one_that_could_not_be_checked(self):
        g = self.board({C1: '(model "${KIPRJMOD}/gone.step") (model "${KAI_TEST_PRIVATE}/a.step")'})
        result, data = self.check(g)
        self.assertEqual((data["models"][0]["state"], [f["status"] for f in data["models"][0]["files"]]),
                         ("unresolved", ["unresolved", "unchecked"]))
        self.assertEqual((result["ok"], [e["reason"] for e in result["errors"]]),
                         (False, ["references kai cannot check: C1"]))

    def test_an_edit_copy_is_checked_with_its_own_model_files(self):
        g = self.board({C1: '(model "${KIPRJMOD}/new.step")'})
        copied = self.run.path / "scratch" / "edit" / "e1" / self.run.meta["project_rel_dir"]
        copied.mkdir(parents=True)
        for path in self.work["dir"].glob(self.run.meta["project_name"] + ".kicad_*"):
            (copied / path.name).write_bytes(path.read_bytes())
        (copied / "new.step").write_text("ISO-10303-21;", encoding="utf-8")
        for selector, states in (("work", ["unresolved"]), ("edit:e1", [])):
            result = assembly(self.run, g, EMPTY, selector=selector, fills="saved")
            self.assertEqual([m["state"] for m in result["data"]["models"]], states, selector)

    def test_a_source_file_kai_does_not_look_at_is_unchecked_not_missing(self):
        gone, link = ({"status": s, "reason": s} for s in ("unresolved", "unchecked"))
        found = pcb_assembly._model("x", set(), [mock.Mock(model=mock.Mock(return_value=f)) for f in (gone, link)])
        self.assertEqual(found["status"], "unchecked")

    @unittest.skipUnless(os.name == "nt", "Windows file attributes")
    def test_an_online_only_model_is_not_downloaded(self):
        (self.work["dir"] / "m.step").write_text("ISO-10303-21;", encoding="utf-8")
        g = self.board({C1: '(model "${KIPRJMOD}/m.step")'})
        with mock.patch.object(pcb_assembly, "RECALL_ON_DATA_ACCESS", stat.FILE_ATTRIBUTE_ARCHIVE):  # any new file
            result, data = self.check(g)
        self.assertEqual((result["ok"], [m["state"] for m in data["models"]]), (False, ["unchecked"]))


class HoleTest(AssemblyRun, unittest.TestCase):
    def test_overlapping_holes_are_listed_with_their_area_and_change_no_state(self):
        g = self.board()  # H1's non-plated 3 mm hole at (40, 10)
        g["pads"].append(pad(5, C2, "1", "SIG", (40, 13), {"F.Cu": [], "B.Cu": []}, kind="thru_hole",
                             drill=drill(40, 13, 2)))  # 3 mm apart, radii 1.5 and 1: no overlap
        g["vias"] = [via(70, "GND", (41.5, 10), drill=0.4), via(71, "GND", (10, 10)), via(72, "GND", (10.3, 10))]
        result, data = self.check(g)  # 71 and 72 only touch
        self.assertTrue(result["ok"], result["errors"])
        pair, = data["overlapping_holes"]
        self.assertEqual([(h["kind"], h["ref"], h["id"], h["plated"], h["pos"]) for h in pair["holes"]],
                         [("pad", "H1", uid(2), False, [40, 10]), ("via", None, uid(70), True, [41.5, 10])])
        big, small, d = 1.5, 0.2, 1.5
        a, b = (math.acos((d * d + r * r - q * q) / (2 * d * r)) for r, q in ((big, small), (small, big)))
        lens = big ** 2 * (a - math.sin(2 * a) / 2) + small ** 2 * (b - math.sin(2 * b) / 2)
        self.assertAlmostEqual(pair["area_mm2"], lens, delta=2e-5)
        self.assertEqual(data["summary"]["overlapping_holes"], 1)
        self.assertTrue(any(uid(70) in line and "non-plated" in line for line in data["listing"]))

    def test_stacked_microvias_share_no_drilled_span(self):
        g = self.board()
        g["layers"] = ["F.Cu", "In1.Cu", "B.Cu"]
        g["pads"] = []
        for below, count in ((("In1.Cu", "B.Cu"), 0), (("F.Cu", "In1.Cu", "B.Cu"), 1)):
            g["vias"] = [{**via(70, "GND", (10, 10), layers=("F.Cu", "In1.Cu")), "kind": "micro"},
                         {**via(71, "GND", (10, 10), layers=below), "kind": "through" if count else "micro"}]
            result, data = self.check(g)
            self.assertTrue(result["ok"], result["errors"])
            self.assertEqual(len(data["overlapping_holes"]), count)


class ExposedPadTest(AssemblyRun, unittest.TestCase):
    PAD = {"ref": "J1", "pad": "9"}

    def paste(self, **change):
        """Four 1 x 1 mm openings on a 4 x 4 mm land around (25, 20), one of them half off the land."""
        def opening(n, x, y):
            return {"id": uid(n), "footprint": J1, "kind": "pad", "side": "F", "margin_mm": [0, 0],
                    "polygons": [rect(x - .5, y - .5, x + .5, y + .5)]}
        return {"kicad_version": "synthetic", "tolerance": 0.001, "unsupported": [],
                "openings": [opening(80, 24, 19), opening(81, 26, 19), opening(82, 24, 21), opening(83, 27, 21),
                             {**opening(84, 25, 20), "side": "B"}, opening(85, 40, 30)],
                "vias": {uid(90): {"filled": True, "capped": True}, uid(91): {"filled": False, "capped": False},
                         uid(92): {"filled": True, "capped": False}}, **change}

    def measured(self, paste, extra=None, returncode=0):
        g = self.board(extra)
        g["pads"].append(pad(9, J1, "9", "GND", (25, 20), {"F.Cu": [rect(23, 18, 27, 22)]}))
        g["vias"] = [via(90, "GND", (25, 20)), via(91, "GND", (25, 21)), via(92, "GND", (35, 20))]
        self.copies = []

        def extract(board, out, *, cwd, env, timeout):
            self.copies.append((board, core.sha256_file(board)))
            if not returncode:
                out.write_text(json.dumps(paste), encoding="utf-8")
            return BackendResult(returncode, "", "no board", 0.1, None)
        with mock.patch.object(pcb_paste, "get_backend", return_value=mock.Mock(extract_paste=extract)):
            result, data = self.check(g, exposed_pads=[self.PAD])
        return result, data["exposed_pads"][0], data

    def test_share_gap_and_via_state_of_a_chosen_pad(self):
        result, row, data = self.measured(self.paste())
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual((row["state"], row["face"], row["openings"], row["pad_mm2"]), ("measured", "F", 4, 16))
        self.assertAlmostEqual(row["paste_mm2"], 4)
        self.assertAlmostEqual(row["paste_share_pct"], 100 * 3.5 / 16)
        self.assertAlmostEqual(row["hole_gap_mm"], 0.35)  # via 91 at x 25, opening 82 ends at x 24.5, drill 0.3
        self.assertEqual((row["nearest_hole"]["id"], row["paste_over_holes_mm2"]), (uid(91), 0))
        self.assertEqual((row["via_count"], row["vias_filled"], row["vias_capped"], row["pad_holes"]), (2, 1, 1, 0))
        self.assertEqual([(v["id"], v["filled"], v["capped"]) for v in row["vias"]],
                         [(uid(90), True, True), (uid(91), False, False)])
        self.assertIn("21.88 % of 16.0000 mm2", " ".join(data["listing"]))
        (copied, digest), = self.copies
        self.assertEqual(digest, core.sha256_file(self.work["pcb"]))
        self.assertNotEqual(copied, self.work["pcb"])
        self.assertFalse(copied.parent.exists())

    def test_paste_over_a_hole_has_no_gap(self):
        paste = self.paste()
        paste["openings"] = [{**paste["openings"][0], "polygons": [rect(23, 18, 27, 22)]}]
        _, row, _ = self.measured(paste)
        self.assertEqual((row["openings"], row["paste_share_pct"], row["hole_gap_mm"]), (1, 100, 0))
        self.assertAlmostEqual(row["paste_over_holes_mm2"], 2 * math.pi * 0.15 ** 2, delta=1e-4)

    def test_a_land_with_thermal_via_pads_needs_a_uuid_and_names_its_holes(self):
        g = self.board()
        g["pads"] += [pad(9, J1, "9", "GND", (25, 20), {"F.Cu": [rect(23, 18, 27, 22)]}),
                      pad(10, J1, "9", "GND", (25, 20), {s: [rect(24.8, 19.8, 25.2, 20.2)] for s in ("F.Cu", "B.Cu")},
                          kind="thru_hole", drill=drill(25, 20, 0.2))]
        backend = mock.Mock(extract_paste=lambda board, out, **_: (
            out.write_text(json.dumps(self.paste()), encoding="utf-8"), BackendResult(0, "", "", 0.1, None))[1])
        with mock.patch.object(pcb_paste, "get_backend", return_value=backend):
            result, _ = self.check(g, exposed_pads=[self.PAD])
            self.assertIn("select the pad by uuid", result["errors"][0]["reason"])
            result, data = self.check(g, exposed_pads=[{"uuid": uid(9)}])
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual((data["exposed_pads"][0]["via_count"], data["exposed_pads"][0]["pad_holes"]), (0, 1))
        self.assertIn("1 pad holes (filling unknown)", " ".join(data["listing"]))

    def test_no_opening_is_a_measured_zero_and_no_gap(self):
        result, row, _ = self.measured(self.paste(openings=[]))
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual((row["openings"], row["paste_share_pct"], row["hole_gap_mm"], row["nearest_hole"]),
                         (0, 0, None, None))

    def test_what_is_not_exact_needs_input(self):
        off, on = ({"id": uid(80), "side": "F", "reason": "margin", "box": b} for b in ([0, 0, 1, 1], [26, 21, 30, 30]))
        self.assertTrue(self.measured(self.paste(unsupported=[off, {**on, "side": "B"}]))[0]["ok"])
        unknown = {**self.paste()["vias"], uid(90): {"filled": None, "capped": True}}
        for paste, code in ((self.paste(unsupported=[on]), 0), (self.paste(vias=unknown), 0), (None, 2)):
            result, row, _ = self.measured(paste, returncode=code)
            self.assertEqual((result["completeness"], row), ("incomplete", {"name": "J1.9", "state": "needs_input"}))
            self.assertEqual(result["errors"][0]["path"], "/assembly/exposed_pads/J1.9")

    def test_only_a_listed_and_fitted_pad_starts_kicad(self):
        with mock.patch.object(pcb_paste, "get_backend", side_effect=AssertionError("KiCad started")):
            _, data = self.check(self.board())
        self.assertEqual(data["exposed_pads"], [])
        self.assertTrue(any("does not list in exposed_pads" in line for line in data["not_assessed"]))
        result, row, _ = self.measured(self.paste(), {J1: "(attr smd dnp)"})
        self.assertEqual((result["ok"], row["state"], self.copies), (True, "not_fitted", []))


class PowerLoopTest(AssemblyRun, unittest.TestCase):
    PADS = [{"ref": "C1", "pad": "1"}, {"ref": "C2", "pad": "1"}, {"ref": "C2", "pad": "2"}, {"ref": "C1", "pad": "2"}]

    def loop(self, *tracks, pads=PADS, extra=None):
        """C1 (left) and C2 (right), pad 1 of each at y = 10 on SIG and pad 2 at y = 14 on GND."""
        g = self.board(extra)
        g["pads"] = [pad(n, fp, number, net, (x, y), {"F.Cu": [rect(x - .5, y - .5, x + .5, y + .5)]})
                     for n, fp, number, net, x, y in ((1, C1, "1", "SIG", 5, 10), (2, C1, "2", "GND", 5, 14),
                                                      (3, C2, "1", "SIG", 15, 10), (4, C2, "2", "GND", 15, 14))]
        g["tracks"] = list(tracks)
        result, data = self.check(g, power_loops=[{"name": "buck", "pads": pads}])
        return result, data["power_loops"][0]

    def test_legs_reuse_the_routed_path_and_enclose_an_area(self):
        with mock.patch.object(pcb_path.Board, "leg", autospec=True, side_effect=pcb_path.Board.leg) as leg:
            result, loop = self.loop(seg(50, (5, 10), (15, 10), "SIG"), seg(51, (15, 14), (5, 14), "GND"))
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(leg.call_count, 2)
        self.assertEqual([x["kind"] for x in loop["legs"]], ["copper", "component"] * 2)
        self.assertEqual((loop["state"], loop["vias"]), ("measured", 0))
        self.assertAlmostEqual(loop["total_mm"], 20)
        self.assertAlmostEqual(loop["area_mm2"], 40)

    def test_a_loop_through_a_part_marked_dnp_is_not_measured(self):
        result, loop = self.loop(seg(50, (5, 10), (15, 10), "SIG"), seg(51, (15, 14), (5, 14), "GND"),
                                 extra={C1: "(attr smd dnp)"})
        self.assertEqual((result["ok"], loop), (True, {"name": "buck", "state": "not_fitted", "legs": []}))

    def test_unrouted_or_undefined_legs_give_no_total(self):
        _, loop = self.loop(seg(50, (5, 10), (15, 10), "SIG"))
        self.assertEqual((loop["state"], loop["total_mm"], loop["area_mm2"]), ("unreached", None, None))
        for pads in ([self.PADS[0], self.PADS[2], self.PADS[1], self.PADS[3]],
                     [{"ref": "C9", "pad": "1"}, *self.PADS[1:]]):
            result, loop = self.loop(pads=pads)
            self.assertEqual((result["completeness"], loop["state"]), ("incomplete", "needs_input"))


class CommandTest(AssemblyRun, unittest.TestCase):
    def test_incomplete_result_prints_one_json_value_with_findings_and_a_highlight(self):
        write(self.run, "scratch/g.json", self.board())
        self.run.meta["profile"] = {"assembly": {"plugs": [plug()]}}
        self.run.save()
        before = core.sha256_file(self.work["pcb"])
        code, out, err = kai_pcb("assembly", self.run.path, "--geometry", "scratch/g.json", "--fills", "saved")
        self.assertEqual(code, 1, err)
        summary = json.loads(out)
        self.assertEqual((summary["ok"], summary["completeness"]), (False, "incomplete"))
        self.assertEqual(summary["summary"]["envelopes"], {"conflict": 1})
        self.assertIn("mating force", " ".join(summary["not_assessed"]))
        self.assertTrue(any("board edge" in line for line in summary["listing"]))
        self.assertEqual(summary["summary"]["models_scope"], {"listed": "exceptions", "fitted": 5, "states": {"ok": 5}})
        drawn = json.loads(Path(summary["files"][0]).read_text(encoding="utf-8"))
        self.assertEqual(drawn["polylines"][0][0], [21, 39])
        self.assertEqual(core.sha256_file(self.work["pcb"]), before)
        self.run.meta["profile"] = {"assembly": {"plugs": [{}]}}
        self.run.save()
        code, _, err = kai_pcb("assembly", self.run.path, "--geometry", "scratch/g.json", "--fills", "saved")
        self.assertEqual((code, len(self.outputs(self.run, "assembly"))), (2, 1), err)
        self.run.meta["profile"] = {"assembly": EMPTY}
        self.run.save()
        code, out, err = kai_pcb("assembly", self.run.path, "--geometry", "scratch/g.json", "--fills", "saved",
                                 "--all-models")
        self.assertEqual(code, 0, err)
        self.assertEqual(sum(line.startswith("3D model of") for line in json.loads(out)["listing"]), 5)


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadAssemblyTest(AssemblyRun, unittest.TestCase):
    def test_the_polygon_frame_and_file_fields_are_kicad_s(self):
        """A pad at (3, 1) of the footprint editor lies under the polygon around (3, 1) for any turn and side."""
        def part(n, ref, x, body=""):
            return (f'(footprint "L:{ref}" (layer "F.Cu") (uuid "{uid(n)}") (at {x} 15) '
                    f'(property "Reference" "{ref}" (at 0 -1 0) (layer "F.SilkS") (uuid "{uid(n + 1)}") {FONT}) '
                    f'(property "Value" "v" (at 0 1 0) (layer "F.Fab") (uuid "{uid(n + 2)}") {FONT}) '
                    f'(pad "1" smd rect (at 3 1) (size 0.4 0.4) (layers "F.Cu") (uuid "{uid(n + 3)}")) {body})')
        self.work["pcb"].write_text(kboard(
            part(0x300, "J1", 10, '(model "${KIPRJMOD}/x.step")'), part(0x310, "J2", 25), part(0x320, "J3", 35),
            cutout=False), encoding="utf-8")
        script = """if 1:
            import pcbnew, sys
            b = pcbnew.LoadBoard(sys.argv[1])
            f = {x.GetReference(): x for x in b.GetFootprints()}
            f["J1"].SetOrientationDegrees(30)
            models = f["J1"].Models()
            models[0].m_Show = False
            f["J2"].SetOrientationDegrees(70)
            f["J2"].Flip(f["J2"].GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            f["J3"].SetDNP(True)
            pcbnew.SaveBoard(sys.argv[1], b, True)"""
        subprocess.run([core.KICAD_PY, "-c", script, self.work["pcb"]], check=True, capture_output=True, timeout=60)
        snap = snapshot(self.run)
        self.assertTrue(snap.result["ok"], snap.result["errors"])
        tip = [[2.8, 0.8], [3.2, 0.8], [3.2, 1.2], [2.8, 1.2]]
        probes = [plug(name=ref, ref=ref, polygon=tip, z_mm=[0, 5]) for ref in ("J1", "J2")]
        zero = [{"footprint": f"L:J{n}", "height_mm": 0, "basis": "fixture"} for n in (1, 2)]
        result, data = self.check(copy.deepcopy(snap.result["data"]), probes=probes, heights=zero)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual([(e["face"], e["contacts"], e["state"]) for e in data["envelopes"]],
                         [("F", ["1"], "clear"), ("B", ["1"], "clear")])
        pads = {p["footprint"]: p["pos"] for p in snap.result["data"]["pads"]}
        for e, owner in zip(data["envelopes"], (0x300, 0x310)):
            centre = [sum(p[i] for p in e["polygon"]) / 4 for i in (0, 1)]
            self.assertLess(math.dist(centre, pads[uid(owner)]), 2e-6)
        self.assertEqual((data["not_fitted"], [m["state"] for m in data["models"]]), (["J3"], ["hidden", "no_model"]))

    def test_openings_are_what_kicad_plots(self):
        """Expected areas come from the apertures of KiCad 10.0.7's paste Gerber for the same pads and margins."""
        def shape(n, form, margin="", at="0 0", size="4 2", layers='"F.Cu" "F.Paste"'):
            return (f'(pad "{n}" smd {form} (at {at}) (size {size}) (layers {layers}) {margin} (uuid "{uid(n)}"))')
        absolute, ratio = "(solder_paste_margin -0.1)", "(solder_paste_margin_ratio -0.1)"
        rounded = "(roundrect_rratio 0.25)"
        pads = [shape(0x401, "rect"), shape(0x402, "rect", absolute, "6 0"), shape(0x403, "rect", ratio, "12 0"),
                shape(0x404, "oval", absolute, "0 4"), shape(0x405, "roundrect", rounded + absolute, "6 4"),
                shape(0x406, "roundrect", rounded + ratio, "12 4"), shape(0x407, "circle", absolute, "0 8", "2 2"),
                shape(0x408, "rect", "(solder_paste_margin -1)", "6 8"),
                shape(0x409, "rect", "(solder_paste_margin 0.1)", "12 8"),
                shape(0x40A, "rect", "", "0 12", "4 4", '"F.Cu" "F.Mask"'),
                *(shape(0x410 + i, "rect", "", at, "1.2 1.2", '"F.Paste"')
                  for i, at in enumerate(("-1 11", "1 11", "-1 13", "1 13")))]
        self.work["pcb"].write_text(kboard(
            f'(footprint "L:X" (layer "F.Cu") (uuid "{J1}") (at 10 5) (property "Reference" "J1" (at 0 -3 0) '
            f'(layer "F.SilkS") (uuid "{uid(0x421)}") {FONT}) (property "Value" "v" (at 0 1 0) (layer "F.Fab") '
            f'(uuid "{uid(0x422)}") {FONT}) {" ".join(pads)})',
            kvia(0x430, "GND", 10, 17), kvia(0x431, "GND", 11.7, 17),
            f'(gr_rect (start 30 10) (end 32 11) (stroke (width 0) (type default)) (fill solid) (layer "B.Paste") '
            f'(uuid "{uid(0x440)}"))'), encoding="utf-8")
        script = """if 1:
            import pcbnew, sys
            b = pcbnew.LoadBoard(sys.argv[1])
            b.GetDesignSettings().m_CapVias = True
            for via in b.GetTracks():  # KiCad reads this older file format with explicit "not filled, not capped"
                via.SetCappingMode(pcbnew.CAPPING_MODE_FROM_BOARD)
                if via.GetPosition().x == pcbnew.FromMM(10):
                    via.SetFillingMode(pcbnew.FILLING_MODE_FILLED)
            pcbnew.SaveBoard(sys.argv[1], b, True)"""
        subprocess.run([core.KICAD_PY, "-c", script, self.work["pcb"]], check=True, capture_output=True, timeout=60)
        before = core.sha256_file(self.work["pcb"])
        paste = pcb_paste.extract(self.run, self.work["pcb"], pcb_io.input_hashes(self.run, self.work["pcb"]), 120)
        area = {o["id"]: sum(p.area for p in pcb_assembly.polygons(o["polygons"])) for o in paste["openings"]}
        expected = {0x401: 8, 0x402: 3.8 * 1.8, 0x403: 3.2 * 1.6, 0x404: 2 * 1.8 + math.pi * 0.9 ** 2,
                    0x405: 3.8 * 1.8 - (4 - math.pi) * 0.4 ** 2, 0x406: 3.2 * 1.6 - (4 - math.pi) * 0.4 ** 2,
                    0x407: math.pi * 0.9 ** 2, 0x440: 2, **dict.fromkeys(range(0x410, 0x414), 1.44)}
        self.assertEqual(set(area), {uid(n) for n in expected})  # 0x408 shrinks to nothing, 0x40A has no paste
        for n, value in expected.items():
            self.assertAlmostEqual(area[uid(n)], value, delta=0.01, msg=hex(n))
        self.assertEqual([u["id"] for u in paste["unsupported"]], [uid(0x409)])
        self.assertEqual(paste["vias"], {uid(0x430): {"filled": True, "capped": True},
                                         uid(0x431): {"filled": False, "capped": True}})
        g = snapshot(self.run).result["data"]
        result, data = self.check(g, exposed_pads=[{"ref": "J1", "pad": str(0x40A)}, {"ref": "J1", "pad": str(0x409)}])
        row, grown = data["exposed_pads"]
        self.assertEqual((row["openings"], row["via_count"], row["vias_filled"], row["vias_capped"]), (4, 2, 1, 2))
        self.assertAlmostEqual(row["paste_share_pct"], 36, places=6)
        self.assertAlmostEqual(row["hole_gap_mm"], math.hypot(0.1, 0.4) - 0.15, places=5)
        self.assertEqual((result["completeness"], grown["state"]), ("incomplete", "needs_input"))
        self.assertEqual(core.sha256_file(self.work["pcb"]), before)


if __name__ == "__main__":
    unittest.main()
