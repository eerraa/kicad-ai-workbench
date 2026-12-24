"""Explaining rejected builds: hand-made boards whose taken-over copper is known, and KiCad's own takeover."""
import contextlib
import copy
import io
import math
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, dispatch, edit, pcb_build, pcb_build_diag  # noqa: E402
from kai.pcb_build import BuildError, Rejection, build, verify_changes  # noqa: E402
from kai.pcb_contract import validate_geometry  # noqa: E402
from kai.pcb_query import Budgets, Clock  # noqa: E402
from test_acceptance import uid  # noqa: E402
from test_pcb_build import KICAD, NEW_SEGMENT, R3, R3_PAD1, TempRuns, delta, square, tree  # noqa: E402

COMMON = {"locked": False, "group": None}


def rect(x, y, w=1.0, h=1.0):
    return [{"outer": square(x - w / 2, y - h / 2, x + w / 2, y + h / 2), "holes": []}]


def footprint(n, ref, x, y, *nets):
    """A footprint at (x, y) with 1 x 1 mm SMD pads "1", "2", ... every 2 mm to the right; pad UUIDs n+1, n+2, ..."""
    fp = {"id": uid(n), "ref": ref, "pos": [x, y], "rotation": 0, "side": "F", "courtyards": {},
          "reference_text": {"pos": [x, y - 1], "rotation": 0, "layer": "F.SilkS"}, **COMMON}
    pads = [{"id": uid(n + 1 + i), "footprint": uid(n), "number": str(i + 1), "net": net, "pos": [x + 2 * i, y],
             "rotation": 0, "kind": "smd", "plated": False, "layers": ["F.Cu"], "copper": {"F.Cu": rect(x + 2 * i, y)},
             "drill": None, "clearance": {"pad": None, "footprint": None}, **COMMON} for i, net in enumerate(nets)]
    return fp, pads


def track(n, net, start, end):
    return {"id": uid(n), "net": net, "layer": "F.Cu", "kind": "segment", "start": start, "end": end, "width": 0.2,
            "length": ((end[0] - start[0]) ** 2 + (end[1] - start[1]) ** 2) ** 0.5, **COMMON}


def via(n, net, x, y):
    return {"id": uid(n), "net": net, "pos": [x, y], "kind": "through", "layers": ["F.Cu", "B.Cu"], "diameter": 0.6,
            "drill": 0.3, "copper": {layer: rect(x, y, 0.6, 0.6) for layer in ("F.Cu", "B.Cu")}, **COMMON}


def board(u1=(10, 10)):
    """U1 (pads A, B), R1 (pad C) with a track to (20, 24), GND vias at (15, 10), (17, 10) and a lone one."""
    parts = [footprint(0x10, "U1", *u1, "A", "B"), footprint(0x20, "R1", 20, 20, "C")]
    geometry = {
        "schema": "kai.pcb-geometry/1",
        "provenance": {"input_hashes": {"board": "a" * 64, "project": "b" * 64, "rules": None},
                       "kicad_version": "10.0", "tolerance": 0.005, "fill_mode": "saved", "simulated_removals": []},
        "units": "mm", "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"}, "layers": ["F.Cu", "B.Cu"],
        "nets": ["", "A", "B", "C", "GND"], "outline": [{"outer": square(0, 0, 40, 40), "holes": []}],
        "footprints": [fp for fp, _ in parts], "pads": [p for _, pads in parts for p in pads],
        "tracks": [track(0x30, "C", [20, 20], [20, 24]), track(0x31, "C", [20, 24], [24, 24])],
        "vias": [via(0x40, "GND", 15, 10), via(0x41, "GND", 17, 10), via(0x42, "GND", 35, 35)], "zones": [],
        "unsupported": []}
    return validate_geometry(geometry)


class ExplainTest(unittest.TestCase):
    def setUp(self):
        self.before = board()

    def explain(self, after, ops, *, order=None, limit=50, budgets=Budgets()):
        """The diagnosis of a rejected edit, and the error verify_changes raised for it."""
        after["provenance"]["input_hashes"]["board"] = "d" * 64
        spec, generated = delta(ops), [None] * len(ops)
        with self.assertRaises(BuildError) as raised:
            verify_changes(self.before, after, spec, generated)
        rejection = Rejection(self.before, after, spec, order or list(range(len(ops))), generated, generated, False)
        return pcb_build_diag.explain(rejection, raised.exception, clock=Clock(time.perf_counter(), budgets),
                                      limit=limit), raised.exception

    @staticmethod
    def item(geometry, n):
        return next(i for kind in ("pads", "tracks", "vias") for i in geometry[kind] if i["id"] == uid(n))

    def moved(self):
        """U1 moved 5 mm right: its pads land on the vias at (15, 10) and (17, 10), which take their nets."""
        after = board(u1=(15, 10))
        self.item(after, 0x40)["net"], self.item(after, 0x41)["net"] = "A", "B"
        return after

    MOVE = {"op": "placement", "id": uid(0x10), "value": [15, 10, 0, "F"]}

    def test_every_takeover_by_a_moved_footprint_names_its_pad_and_operation(self):
        text = {"op": "reference_text", "id": uid(0x20), "pos": [20, 19], "rotation": 0}
        result, error = self.explain(self.moved(), [text, self.MOVE], order=[1, 0])
        self.assertEqual(error.path, f"/vias/{uid(0x40)}/net")  # verify_changes still stops at the first
        self.assertEqual(result["error"], {"path": error.path, "reason": error.reason})
        self.assertEqual((result["total_unexplained"], result["truncated"], result["analysis"]["status"]),
                         (2, False, "complete"))
        for item, n, x, net, pad in zip(result["items"], (0x40, 0x41), (15, 17), "AB", "12", strict=True):
            self.assertEqual((item["id"], item["net"]), (uid(n), {"before": "GND", "after": net}))
            self.assertEqual((item["position_mm"], item["layers"]), ([x, 10], ["F.Cu", "B.Cu"]))
            self.assertEqual([(c["ref"], c["pad"], c["net_before"], c["net_after"], c["distance_mm"])
                              for c in item["contacts"]], [("U1", pad, net, net, 0.0)])
            implicated, = item["implicated"]
            self.assertEqual((implicated["operation_index"], implicated["execution_position"], implicated["op"],
                              implicated["basis"], implicated["certainty"]),
                             (1, 0, "placement", "moved_footprint", "connected_component"))

    def test_tracks_behind_a_pad_net_change_are_implicated_through_the_component(self):
        after = copy.deepcopy(self.before)
        for n in (0x21, 0x30, 0x31):
            self.item(after, n)["net"] = "A"
        result, _ = self.explain(after, [{"op": "pad_net", "id": uid(0x21), "net": "A"}])
        near, far = result["items"]
        self.assertEqual((near["start"], near["end"], near["net"]), ([20, 20], [20, 24], {"before": "C", "after": "A"}))
        self.assertEqual(far["contacts"][0]["distance_mm"], 3.4)  # joined through the first track only
        for item in (near, far):
            self.assertEqual([(e["operation_index"], e["basis"], e["through"]) for e in item["implicated"]],
                             [(0, "pad_net_changed", {"kind": "pads", "id": uid(0x21)})])
            self.assertEqual((item["contacts"][0]["net_before"], item["contacts"][0]["net_after"]), ("C", "A"))

    def test_a_change_other_than_a_net_implicates_no_operation(self):
        after = copy.deepcopy(self.before)
        self.item(after, 0x21)["net"] = self.item(after, 0x30)["net"] = self.item(after, 0x31)["net"] = "A"
        self.item(after, 0x31)["width"] = 0.3
        result, _ = self.explain(after, [{"op": "pad_net", "id": uid(0x21), "net": "A"},
                                         {"op": "track_net", "id": uid(0x30), "net": "A"},
                                         {"op": "track_net", "id": uid(0x31), "net": "A"}])
        item, = result["items"]
        self.assertEqual(item["changes"], [{"field": "width", "before": 0.2, "after": 0.3,
                                            "reason": "changed without an operation that sets it"}])
        self.assertEqual((item["contact_count"], item["implicated"]), (1, []))

    def test_copper_without_contact_falls_back_to_changed_pads_nearby_only(self):
        after = copy.deepcopy(self.before)
        self.item(after, 0x42)["net"] = "A"
        result, _ = self.explain(after, [])
        self.assertEqual((result["items"][0]["contacts"], result["items"][0]["implicated"]), ([], []))
        self.before["vias"][0]["pos"] = [18.4, 10]  # 0.6 mm of air to U1.2 once that stands at (17, 10)
        self.before["vias"][0]["copper"] = {layer: rect(18.4, 10, 0.6, 0.6) for layer in ("F.Cu", "B.Cu")}
        self.before["vias"][1]["net"] = "B"
        after = board(u1=(15, 10))
        after["vias"] = copy.deepcopy(self.before["vias"])
        self.item(after, 0x40)["net"] = "C"
        result, _ = self.explain(after, [self.MOVE])
        item, = result["items"]
        self.assertEqual([(c["ref"], c["pad"], c["distance_mm"], c["basis"]) for c in item["contacts"]],
                         [("U1", "2", 0.6, "nearest_only")])
        self.assertEqual((item["contact_count"], item["implicated"][0]["certainty"]), (0, "nearest_only"))

    def test_names_from_the_board_cannot_steer_the_terminal(self):
        self.assertEqual(core.visible("RF\n ok\x1b[2K\x9b\u2028\u202e µ한 C:\\n"),
                         "RF\\n ok\\x1b[2K\\x9b\\u2028\\u202e µ한 C:\\n")
        item = {"kind": "pads", "id": "1", "position_mm": [0, 0], "layers": ["F.Cu"], "pad_number": "1\n",
                "footprint": {"ref": "U1\x1b[1A"}, "net": {"before": "A\nB", "after": None}, "changes": [],
                "contacts": None, "implicated": []}
        line = pcb_build_diag._line(item)
        self.assertTrue(line.isprintable(), line)
        self.assertIn("U1\\x1b[1A.1\\n", line)

    def test_items_beyond_the_limit_are_counted(self):
        result, _ = self.explain(self.moved(), [self.MOVE], limit=1)
        self.assertEqual((len(result["items"]), result["total_unexplained"], result["truncated"]), (1, 2, True))

    def test_a_requested_net_the_board_does_not_hold_is_listed(self):
        result, error = self.explain(copy.deepcopy(self.before), [{"op": "track_net", "id": uid(0x30), "net": "A"}])
        self.assertEqual(error.path, "/operations/0/net")
        item, = result["items"]
        self.assertEqual((item["changes"][0]["requested"], item["changes"][0]["after"]), ("A", "C"))
        self.assertEqual(([c["ref"] for c in item["contacts"]], result["analysis"]["status"]), (["R1"], "complete"))

    def test_what_was_not_analysed_is_incomplete_never_clean(self):
        after = copy.deepcopy(self.before)
        after["outline"] = [{"outer": square(0, 0, 41, 40), "holes": []}]
        result, _ = self.explain(after, [])
        self.assertEqual((result["items"], result["analysis"]["status"]), ([], "incomplete"))
        self.assertIn("/outline", result["analysis"]["notes"][0])
        result, _ = self.explain(self.moved(), [self.MOVE], budgets=Budgets(max_pairs=1))
        self.assertEqual((result["total_unexplained"], result["analysis"]["status"]), (2, "incomplete"))
        self.assertEqual([i["contacts"] for i in result["items"]], [None, None])

    def test_an_operation_value_beside_an_item_change_is_never_reported_complete(self):
        after = board(u1=(16, 10))  # U1 was to stand at (15, 10)
        self.item(after, 0x40)["net"] = "A"
        result, error = self.explain(after, [self.MOVE])
        self.assertEqual((error.path, result["total_unexplained"]), (f"/vias/{uid(0x40)}/net", 1))
        self.assertEqual(result["analysis"], {"status": "incomplete", "notes": [
            "not an item change listed here: /operations/0/value: footprint is at [16, 10] 0 F"]})
        after = copy.deepcopy(self.before)
        del after["footprints"][0], after["pads"][:2]
        result, error = self.explain(after, [self.MOVE])
        self.assertEqual((error.path, result["total_unexplained"]), (f"/footprints/{uid(0x10)}", 3))
        self.assertIn("/operations/0: its item is not on the board", result["analysis"]["notes"][0])

    def test_bounds_are_those_of_the_copper(self):
        def on_circle(degrees):  # radius 5 mm around (30, 30)
            return [30 + 5 * math.cos(math.radians(degrees)), 30 + 5 * math.sin(math.radians(degrees))]
        self.before["tracks"].append({**track(0x32, "C", on_circle(60), on_circle(180)), "kind": "arc",
                                      "mid": on_circle(120), "length": 5 * math.radians(120)})
        after = copy.deepcopy(self.before)
        for n in (0x30, 0x32):
            self.item(after, n)["locked"] = True
        self.item(after, 0x21)["rotation"] = 90
        self.item(after, 0x42)["drill"] = 0.2
        items = {i["id"]: i for i in self.explain(after, [])[0]["items"]}
        self.assertEqual(items[uid(0x30)]["bounds_mm"], [19.9, 19.9, 20.1, 24.1])
        self.assertEqual(items[uid(0x21)]["bounds_mm"], [19.5, 19.5, 20.5, 20.5])
        self.assertEqual(items[uid(0x42)]["bounds_mm"], [34.7, 34.7, 35.3, 35.3])
        arc = items[uid(0x32)]
        self.assertEqual(arc["position_mm"], on_circle(120))
        # Its lowest point (30, 35) lies between start and mid; round ends reach 0.1 mm past the centreline's.
        for value, exact in zip(arc["bounds_mm"], (24.9, 29.9, 32.5 + 0.1, 35.1), strict=True):
            self.assertAlmostEqual(value, exact, delta=0.01)

    def test_pictures_name_only_the_footprints_they_outline(self):
        far = track(0x32, "C", [24, 24], [39, 24])
        self.before["tracks"] += [far, track(0x33, "C", [39, 24], [39, 39])]  # R1.1 is 19 mm from the last one
        after = copy.deepcopy(self.before)
        self.item(after, 0x21)["rotation"] = 90
        self.item(after, 0x33)["locked"] = True
        result, _ = self.explain(after, [])
        notes = []
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(pcb_build_diag.pcb_render, "available_png_renderer", return_value=None):
            pictures = pcb_build_diag._pictures(Path(folder), after, result["items"],
                                                Clock(time.perf_counter(), Budgets()), notes)
        self.assertEqual([(p["items"], p["highlighted"], p["completeness"]) for p in pictures], [
            ([uid(0x21)], ["R1"], "complete"), ([uid(0x33)], [], "complete")])
        self.assertEqual([p["outlined_items"] for p in pictures], [[uid(0x21)], [uid(0x33)]])
        self.assertEqual((result["items"][1]["contacts"][0]["ref"], notes), ("R1", []))

    def test_pictures_left_out_for_lack_of_time_are_noted(self):
        notes, clock = [], Clock(time.perf_counter() - 2, Budgets(timeout_s=1))
        self.assertEqual(pcb_build_diag._pictures(
            None, self.before, [{"id": uid(0x21), "bounds_mm": [0, 0, 1, 1], "layers": ["F.Cu"]}], clock, notes), [])
        self.assertEqual(notes, ["time for 0 of up to 3 pictures only"])


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadDiagnosisTest(TempRuns, unittest.TestCase):
    """R3 (pad 1 on net A) moved onto the board's GND via, which KiCad then puts on net A."""
    OPS = [{"op": "add_segment", "item": NEW_SEGMENT}, {"op": "placement", "id": R3, "value": [33.5, 10, 0, "F"]}]

    def rejected(self, run, spec, **kw):
        with self.assertRaises(BuildError) as raised:
            build(run, "e1", spec, **kw)
        self.assertEqual((raised.exception.path, raised.exception.reason),
                         (f"/vias/{uid(0x106)}/net", "changed without an operation that sets it"))
        return raised.exception

    def test_a_rejected_build_is_explained_outside_the_edit_copy(self):
        run = self.make_run()
        error = self.rejected(run, self.bound(run, self.OPS))
        self.assertFalse((run.path / "scratch/edit/e1").exists())
        path, = (run.path / "scratch/pcb").glob("build-diagnosis-*/diagnosis.json")
        result = core.read_json(path)
        item, = result["items"]
        self.assertEqual((item["net"], item["contacts"][0]["id"]), ({"before": "GND", "after": "A"}, R3_PAD1))
        self.assertEqual((item["implicated"][0]["operation_index"], item["implicated"][0]["execution_position"]),
                         (1, 0))  # placed before the segment was added, though listed after it
        picture, = result["pictures"]
        self.assertEqual((picture["completeness"], picture["highlighted"]), ("complete", ["R3"]))
        self.assertTrue(all((path.parent / name).is_file() for name in picture["files"]))
        self.assertIn("net GND -> A; connected to R3.1; implicated: /operations/1 placement on R3.1",
                      error.__notes__[0])
        self.assertIn("pcb-build-", error.__notes__[-1])
        receipt = core.read_json(next((run.path / "scratch/operations").glob("*/operation.json")))
        self.assertEqual([(s["name"], s["outcome"]) for s in receipt["stages"]][-1], ("apply", "failed"))
        self.assertEqual(receipt["stages"][-1]["artifacts"][0]["path"], path.relative_to(run.path).as_posix())
        self.assertEqual((receipt["terminal"]["outcome"], receipt["terminal"]["error"]),
                         ("failed", f"BuildError: {error}"))

    def test_a_failing_diagnosis_changes_neither_the_error_nor_the_undone_copy(self):
        run = self.make_run()
        edit.edit_prepare(run, "e1")
        root = run.path / "scratch/edit/e1"
        before = tree(root)
        spec = self.bound(run, self.OPS, root / "proj/p.kicad_pcb")
        for failure in (RuntimeError("boom"), SystemExit("boom"), KeyboardInterrupt("boom")):
            with mock.patch.object(pcb_build_diag, "explain", side_effect=failure):
                error = self.rejected(run, spec, continue_edit=True)
            self.assertIn(f"the diagnosis of the rejected edit failed ({type(failure).__name__}: boom)",
                          error.__notes__)
            self.assertEqual(tree(root), before)
        with mock.patch.object(pcb_build, "DIAGNOSIS_S", 1e-9):  # no time at all
            error = self.rejected(run, spec, continue_edit=True)
        self.assertIn("time budget exceeded", error.__notes__[0])
        self.assertEqual(tree(root), before)


class DispatchTest(unittest.TestCase):
    def test_notes_precede_the_unchanged_last_line_and_exit_code(self):
        def handler(_args, _run):
            error = BuildError("/vias/x/net", "changed")
            error.add_note("via x: net GND -> A")
            raise error
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            dispatch.run_pcb_handler(handler, Namespace(pcb_cmd="build"), None)
        self.assertEqual((raised.exception.code, out.getvalue()), (1, ""))
        self.assertEqual(err.getvalue().splitlines(), [
            "via x: net GND -> A", "kai: pcb build: /vias/x/net: changed (the edit copy was left as it was)"])


if __name__ == "__main__":
    unittest.main()
