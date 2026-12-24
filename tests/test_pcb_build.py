"""P8 validated scratch builder on tiny synthetic projects; every expected value is hand-chosen."""
import copy
import json
import math
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import acceptance, core, edit, pcb_build, pcb_io  # noqa: E402
from kai import board as kai_board  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.pcb_build import BuildError, build, check_delta, load_delta, resolve_id, verify_changes  # noqa: E402
from kai.pcb_contract import ContractError, validate_result  # noqa: E402
from kai.run import Run  # noqa: E402
import test_pcb_contract as contract  # noqa: E402  (P1's synthetic canonical geometry)
from test_acceptance import apply_edit, karc, kboard, kfp, kicad_run, kseg, kvia, kzone, uid  # noqa: E402
from test_pcb_drc_diff import entry, report as drc_report  # noqa: E402  (P4's synthetic DRC reports)

KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()


# --------------------------------------------------------------------------
# validation and verification on P1's synthetic geometry (no KiCad)
# --------------------------------------------------------------------------

def geometry():
    """P1's geometry with its rule area (uid 8) owned by the board: J1 uid 1 (pads uid 2/3, both number
    "1"), segment uid 4 (0,0)-(3,4) and arc uid 5 on SIG, via uid 6 and copper zone uid 7 on GND."""
    geom = contract.geometry()
    geom["zones"][1]["footprint"] = None
    return geom


def delta(ops, new_nets=()):
    spec = contract.delta(ops)
    spec["new_nets"] = list(new_nets)
    return spec


def square(x0, y0, x1, y1):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def shifted(polygons, dx):
    return [{"outer": [[x + dx, y] for x, y in p["outer"]], "holes": [[[x + dx, y] for x, y in h] for h in p["holes"]]}
            for p in polygons]


class CheckDeltaTest(unittest.TestCase):
    def items(self, geom):
        segment = {k: v for k, v in geom["tracks"][0].items() if k not in ("id", "length", "locked", "group")}
        via = {k: v for k, v in geom["vias"][0].items() if k not in ("id", "locked", "group")}
        return segment, via

    def assert_bad(self, spec, path, geom=None):
        with self.assertRaises(ContractError) as raised:
            check_delta(spec, geom or geometry())
        self.assertEqual(raised.exception.path, path)

    def test_valid_delta_runs_in_phase_order_whatever_its_array_order(self):
        geom = geometry()
        before = copy.deepcopy(geom)
        segment, via = self.items(geom)
        spec = delta([{"op": "add_segment", "item": segment}, {"op": "track_net", "id": uid(5), "net": "GND"},
                      {"op": "remove", "id": uid(4)}, {"op": "placement", "id": uid(1), "value": [3, 4, 90, "B"]},
                      {"op": "rule_area_translate", "id": uid(8), "offset": [1, -1]},
                      {"op": "reference_text", "id": uid(1), "pos": [1, 2], "rotation": 0},
                      {"op": "pad_net", "id": uid(2), "net": "NEW"}, {"op": "add_via", "item": via},
                      {"op": "refill"}], new_nets=["NEW"])
        self.assertEqual(check_delta(spec, geom), [2, 3, 5, 4, 1, 6, 0, 7, 8])
        self.assertEqual(geom, before)

    def test_executor_limits_fail_before_mutation(self):
        geom = geometry()
        segment, via = self.items(geom)
        twin = copy.deepcopy(geom)
        twin["footprints"].append(dict(copy.deepcopy(twin["footprints"][0]), id=uid(9)))
        cases = [
            (delta([{"op": "placement", "id": uid(1), "value": [1, 2, 0, "F"]}]), "/operations/0/id", twin),
            (delta([{"op": "rule_area_translate", "id": uid(8), "offset": [1, 1]}]), "/operations/0/id",
             contract.geometry()),  # P1's rule area belongs to J1
            (delta([{"op": "pad_net", "id": uid(2), "net": "SIG"}], new_nets=["NEW"]), "/new_nets/0", None),
            (delta([{"op": "placement", "id": uid(1), "value": [3000, 2, 0, "F"]}]), "/operations/0/value/0",
             None),
            (delta([{"op": "rule_area_translate", "id": uid(8), "offset": [2140, 0]}]), "/operations/0/offset/0",
             None),  # the moved outline would leave KiCad's range
            (delta([{"op": "add_segment", "item": dict(segment, width=1e-7)}]), "/operations/0/item/width", None),
            (delta([{"op": "add_segment", "item": dict(segment, end=[0, 1e-7])}]), "/operations/0/item/end", None),
            (delta([{"op": "add_via", "item": dict(via, diameter=0.3000004, drill=0.3)}]),
             "/operations/0/item/drill", None),  # equal once rounded to KiCad's 1 nm
            (delta([{"op": "add_segment", "item": dict(segment, kind="arc")}]), "/operations/0/item/mid", None),
            (delta([{"op": "add_segment", "item": dict(segment, kind="arc", start=[0, 0], mid=[1, 1e-7], end=[2, 0])}]),
             "/operations/0/item/mid", None),  # a straight line once rounded
            (delta([{"op": "add_segment", "item": dict(segment, kind="arc", start=[20, 20], mid=[21.339746, 15],
                                                       end=[30, 30])}]),
             "/operations/0/item/mid", None),  # 270 degrees with 240 of them after mid: KiCad measures 90
            (delta([{"op": "add_segment", "item": dict(segment, kind="arc", start=[20, 20], mid=[25, 20.005],
                                                       end=[30, 20])}]),
             "/operations/0/item/mid", None),  # radius 2.5 m
            (delta([{"op": "rule_area_replace", "id": uid(8), "outline": [
                {"outer": square(0, 0, 4, 4), "holes": [square(5, 5, 6, 6)]}]}]), "/operations/0/outline/0", None),
            (delta([{"op": "rule_area_replace", "id": uid(8), "outline": [
                {"outer": square(0, 0, 4, 4), "holes": []}, {"outer": square(2, 2, 6, 6), "holes": []}]}]),
             "/operations/0/outline", None),
            (delta([{"op": "add_via", "item": dict(via, copper=dict(via["copper"], **{"F.Cu": []}))}]),
             "/operations/0/item/copper/F.Cu", None),
        ]
        for spec, path, geom_case in cases:
            with self.subTest(path=path, op=spec["operations"][0]["op"]):
                self.assert_bad(spec, path, geom_case)

    def test_p1_contract_refusals_still_apply(self):
        self.assert_bad(delta([{"op": "track_net", "id": uid(5), "net": "TYPO"}]), "/operations/0/net")
        self.assert_bad(delta([{"op": "remove", "id": uid(4)}, {"op": "track_net", "id": uid(4), "net": "GND"}]),
                        "/operations/1/id")
        self.assert_bad(delta([{"op": "pad_net", "id": "J1.1", "net": "GND"}]), "/operations/0/id")


class CriticalWarningTest(unittest.TestCase):
    def test_the_nets_and_a_mere_refill_are_named(self):
        zone, track = {"net": "GND", "fills": [1]}, {"net": "CLK"}
        self.assertEqual(pcb_build._critical_warning({
            "critical_net_changes": ["z", "t"], "changes": [
                {"id": "z", "before": zone, "after": {**zone, "fills": [2]}},
                {"id": "t", "before": None, "after": track}, {"id": "x", "before": track, "after": None}]}),
            "items on critical nets changed: 2 on CLK, GND; 1 of them only in the zone fill")


class SelectorAndFileTest(unittest.TestCase):
    def test_refs_and_pad_numbers_resolve_to_exact_ids_or_fail(self):
        geom = geometry()
        self.assertEqual(resolve_id(geom, "J1"), uid(1))
        for args, path in ((("J1", "1"), "/number"), (("J9",), "/ref"), (("J1", "7"), "/number")):
            with self.subTest(args=args), self.assertRaises(ContractError) as raised:
                resolve_id(geom, *args)
            self.assertEqual(raised.exception.path, path)  # J1 has two pads numbered "1"
        geom["pads"][1]["number"] = "2"
        self.assertEqual(resolve_id(geom, "J1", "2"), uid(3))

    def test_delta_files_are_read_strictly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.json"
            for text in ('{"schema": "a", "schema": "b"}', '{"x": NaN}', '{"x": -Infinity}', "{"):
                with self.subTest(text=text), self.assertRaises(ContractError):
                    path.write_text(text, encoding="utf-8")
                    load_delta(path)
            path.write_text(json.dumps(delta([])), encoding="utf-8")
            self.assertEqual(load_delta(path), delta([]))


class VerifyChangesTest(unittest.TestCase):
    def setUp(self):
        self.before = geometry()
        self.after = copy.deepcopy(self.before)
        self.after["provenance"]["input_hashes"]["board"] = "d" * 64

    def item(self, kind, n):
        return next(i for i in self.after[kind] if i["id"] == uid(n))

    def assert_mismatch(self, spec, path, generated=None):
        with self.assertRaises(BuildError) as raised:
            verify_changes(self.before, self.after, spec, generated or [None] * len(spec["operations"]))
        self.assertEqual(raised.exception.path, path)

    def test_requested_and_derived_changes_are_listed_with_exact_snapshots(self):
        self.item("tracks", 5)["net"] = "GND"
        self.item("zones", 8)["outline"] = [{"outer": square(1, -1, 11, 9), "holes": [square(3, 1, 4, 2)]}]
        self.item("vias", 6)["copper"]["In1.Cu"] = []  # KiCad stopped flashing an unconnected layer
        spec = delta([{"op": "track_net", "id": uid(5), "net": "GND"},
                      {"op": "rule_area_translate", "id": uid(8), "offset": [1, -1]}])
        changes = verify_changes(self.before, self.after, spec, [None, None])
        self.assertEqual([c["id"] for c in changes], [uid(5), uid(6), uid(8)])
        self.assertEqual(changes[0]["before"]["net"], "SIG")
        self.assertIs(changes[0]["after"], self.item("tracks", 5))

    def test_unrequested_or_missing_changes_fail(self):
        spec = delta([{"op": "track_net", "id": uid(5), "net": "GND"}])
        self.assert_mismatch(spec, "/operations/0/net")  # the requested change did not happen
        self.item("tracks", 5)["net"] = "GND"
        self.item("tracks", 4)["width"] = 0.3
        self.assert_mismatch(spec, f"/tracks/{uid(4)}/width")
        self.setUp()
        self.after["tracks"] = [t for t in self.after["tracks"] if t["id"] != uid(4)]
        self.assert_mismatch(delta([]), f"/tracks/{uid(4)}")
        self.setUp()
        self.item("tracks", 5)["mid"] = [1, -1.5]  # an arc reshaped without an operation
        self.assert_mismatch(delta([]), f"/tracks/{uid(5)}/mid")

    def move_j1(self, dx):
        """J1 and everything it owns carried dx mm along x, as KiCad moves a footprint."""
        fp = self.item("footprints", 1)
        fp["pos"][0] += dx
        fp["courtyards"] = {layer: shifted(polygons, dx) for layer, polygons in fp["courtyards"].items()}
        fp["reference_text"]["pos"][0] += dx
        for pad in self.after["pads"]:
            pad["pos"][0] += dx
            pad["drill"]["pos"][0] += dx
            pad["copper"] = {layer: shifted(polygons, dx) for layer, polygons in pad["copper"].items()}

    def test_placed_footprint_items_follow_its_rigid_motion_only(self):
        noop = delta([{"op": "placement", "id": uid(1), "value": [1, 1, 0, "F"]}])
        self.assertEqual(verify_changes(self.before, self.after, noop, [None]), [])
        self.item("pads", 3)["drill"]["size"] = [0.5, 1.6]  # a drill resized under a no-op placement
        self.assert_mismatch(noop, f"/pads/{uid(3)}/drill")
        spec = delta([{"op": "placement", "id": uid(1), "value": [2, 1, 0, "F"]}])
        self.setUp()
        self.move_j1(1)
        self.assertEqual([c["id"] for c in verify_changes(self.before, self.after, spec, [None])],
                         [uid(1), uid(2), uid(3)])
        pad = self.item("pads", 2)
        pad["copper"]["In1.Cu"] = shifted(pad["copper"]["In1.Cu"], 0.01)  # beyond the source's 0.001 mm
        self.assert_mismatch(spec, f"/pads/{uid(2)}/copper")
        self.setUp()
        self.move_j1(1)
        self.item("pads", 3)["pos"][0] -= 1  # left behind by its footprint
        self.assert_mismatch(spec, f"/pads/{uid(3)}/pos")
        self.setUp()
        self.move_j1(1)
        self.item("pads", 2)["net"] = "SIG"
        self.assert_mismatch(spec, f"/pads/{uid(2)}/net")

    def test_added_items_must_match_their_declared_item(self):
        declared = {k: v for k, v in self.before["tracks"][0].items() if k not in ("id", "length", "locked", "group")}
        spec = delta([{"op": "add_segment", "item": declared}])
        self.after["tracks"].append(dict(copy.deepcopy(self.before["tracks"][0]), id=uid(30)))
        self.assertEqual(verify_changes(self.before, self.after, spec, [uid(30)])[-1]["before"], None)
        self.assert_mismatch(delta([]), f"/tracks/{uid(30)}")  # added without an operation
        self.item("tracks", 30)["width"] = 0.25
        self.assert_mismatch(spec, f"/tracks/{uid(30)}/width", [uid(30)])
        self.setUp()
        arc = {k: v for k, v in self.item("tracks", 5).items() if k not in ("id", "length", "locked", "group")}
        spec = delta([{"op": "add_segment", "item": arc}])
        added = dict(copy.deepcopy(self.item("tracks", 5)), id=uid(32))
        self.after["tracks"].append(added)
        self.assertEqual(verify_changes(self.before, self.after, spec, [uid(32)])[-1]["after"], added)
        added["mid"] = [added["mid"][0] + 2e-6, added["mid"][1]]
        self.assert_mismatch(spec, f"/tracks/{uid(32)}/mid", [uid(32)])
        added.update(kind="segment")
        del added["mid"]
        self.assert_mismatch(spec, f"/tracks/{uid(32)}/kind", [uid(32)])
        self.setUp()
        via = {k: v for k, v in self.before["vias"][0].items() if k not in ("id", "locked", "group")}
        added = dict(copy.deepcopy(self.before["vias"][0]), id=uid(31))
        self.after["vias"].append(added)
        spec = delta([{"op": "add_via", "item": via}])
        verify_changes(self.before, self.after, spec, [uid(31)])
        moved = [{"outer": [[x + 0.01, y] for x, y in p["outer"]],
                  "holes": [[[x + 0.01, y] for x, y in h] for h in p["holes"]]} for p in added["copper"]["F.Cu"]]
        added["copper"]["F.Cu"] = moved  # 0.01 mm off, beyond the source's 0.001 mm tolerance
        self.assert_mismatch(spec, f"/vias/{uid(31)}/copper", [uid(31)])


# --------------------------------------------------------------------------
# refusals before any write (no KiCad needed: they precede extraction)
# --------------------------------------------------------------------------

def tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): core.sha256_file(p) for p in sorted(root.rglob("*")) if p.is_file()}


def changed(before: dict, after: dict) -> list:
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


class TempRuns:
    def make_run(self, name="20260101-000000-build", board=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        runs = Path(tmp.name) / "runs"
        runs.mkdir()
        patch = mock.patch.object(runmod, "RUNS", runs)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, None)
        project = {"p.kicad_pcb": board or BOARD, "p.kicad_pro": PRO}
        return Run(kicad_run(runs, name, project, project))

    def bound(self, run, ops, board=None, new_nets=()):
        spec = delta(ops, new_nets)
        spec["input_hashes"] = pcb_io.input_hashes(run, board or run.project_files()["pcb"])
        return spec


class RefusalTest(TempRuns, unittest.TestCase):
    OPS = [{"op": "track_net", "id": uid(0x105), "net": "GND"}]

    def test_stale_or_malformed_bindings_write_nothing(self):
        run = self.make_run()
        before = tree(run.path)
        for key in ("board", "project", "rules"):
            spec = self.bound(run, self.OPS)
            spec["input_hashes"][key] = "c" * 64
            with self.subTest(key=key), self.assertRaises(pcb_io.PCBIOError) as raised:
                build(run, "e1", spec)
            self.assertEqual(raised.exception.path, "/input_hashes/" + key)
        with self.assertRaises(ContractError):
            build(run, "e1", [self.OPS])
        self.assertEqual(tree(run.path), before)
        self.assertFalse((run.path / "tmp").exists())

    def test_edit_flow_refusals_come_first(self):
        run = self.make_run()
        edit.edit_prepare(run, "e1")
        copy_before = tree(run.path / "scratch/edit/e1")
        with self.assertRaises(SystemExit):  # a fresh build never replaces an existing copy
            build(run, "e1", self.bound(run, self.OPS))
        with self.assertRaises(pcb_io.PCBIOError):  # nothing to continue
            build(run, "e2", self.bound(run, self.OPS), continue_edit=True)
        work = run.project_files()["pcb"]
        work.write_text(work.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        copy_board = run.path / "scratch/edit/e1/proj/p.kicad_pcb"
        with self.assertRaises(SystemExit):  # work/ changed since the copy was prepared
            build(run, "e1", self.bound(run, self.OPS, copy_board), continue_edit=True)
        run.meta["accepted"].append({"candidate": "manual:E3", "snapshot": "", "at": "", "reason": ""})
        with self.assertRaises(SystemExit):  # an applied label (case-insensitive) is never reused
            build(run, "e3", self.bound(run, self.OPS))
        self.assertEqual(tree(run.path / "scratch/edit/e1"), copy_before)
        self.assertFalse((run.path / "tmp").exists())

    def test_a_hard_linked_copy_board_is_refused(self):
        run = self.make_run()
        edit.edit_prepare(run, "h")
        victim = run.path.parent.parent / "victim.kicad_pcb"
        copy_board = run.path / "scratch/edit/h/proj/p.kicad_pcb"
        victim.write_bytes(copy_board.read_bytes())
        copy_board.unlink()
        os.link(victim, copy_board)
        spec = self.bound(run, self.OPS, run.project_files()["pcb"])
        with self.assertRaises(pcb_io.PCBIOError):
            build(run, "h", spec, continue_edit=True)
        self.assertEqual(victim.read_bytes(), run.project_files()["pcb"].read_bytes())
        self.assertFalse((run.path / "tmp").exists())

    @unittest.skipUnless(os.name == "nt", "junctions are Windows-only")
    def test_a_junctioned_edit_folder_is_refused(self):
        import _winapi
        run = self.make_run()
        outside = run.path.parent.parent / "outside"
        outside.mkdir()
        (run.path / "scratch/edit").mkdir(parents=True)
        _winapi.CreateJunction(str(outside), str(run.path / "scratch/edit/j"))
        with self.assertRaises(SystemExit):
            build(run, "j", self.bound(run, self.OPS))
        self.assertEqual(list(outside.iterdir()), [])

    def test_pad_net_continue_fails_with_primary_schematic_reason_without_stale_parity(self):
        run = self.make_run()
        work_sch = run.project_files()["dir"] / "p.kicad_sch"
        work_sch.write_text("(kicad_sch)\n", encoding="utf-8")
        edit.edit_prepare(run, "e1")
        copy_root = run.path / "scratch/edit/e1"
        copy_board = copy_root / "proj/p.kicad_pcb"
        (copy_root / "proj/p.kicad_sch").write_text("(kicad_sch (broken))\n", encoding="utf-8")
        report_path = run.reports / "edit-e1.json"
        nested = run.reports / "edit-e1"
        nested.mkdir(parents=True)
        core.write_json(report_path, {"prior": True})
        core.write_json(nested / "drc-candidate.raw.json", drc_report())  # stale valid DRC from an earlier round
        prior_board = copy_board.read_bytes()
        prior_report = report_path.read_bytes()
        prior_drc = (nested / "drc-candidate.raw.json").read_bytes()

        spec = self.bound(run, [{"op": "pad_net", "id": uid(2), "net": "GND"}], copy_board)
        before_geom = geometry()
        before_geom["provenance"]["input_hashes"] = dict(spec["input_hashes"])

        def fake_extract(_run, board, hashes, temp, _timeout, **_kw):
            inputs = temp / "input"
            inputs.mkdir()
            src = inputs / board.name
            for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
                if board.with_suffix(suffix).exists():
                    core.copy_file(board.with_suffix(suffix), src.with_suffix(suffix))
            src_json = temp / "source.json"
            core.write_json(src_json, before_geom)
            return src, src_json, copy.deepcopy(before_geom)

        def fake_apply(_run, src_board, _src_path, before, _delta, _order, out_board, temp, _timeout, **_kw):
            out_board.parent.mkdir(parents=True, exist_ok=True)
            for suffix in (".kicad_pro", ".kicad_dru"):
                if src_board.with_suffix(suffix).exists():
                    core.copy_file(src_board.with_suffix(suffix), out_board.with_suffix(suffix))
            out_board.write_bytes(prior_board + b"\n; modified\n")
            out_hashes = pcb_io.input_hashes(run, out_board)
            after_geom = copy.deepcopy(before)
            after_geom["provenance"]["input_hashes"] = out_hashes
            core.write_json(temp / "after.json", after_geom)
            payload = {"provenance": copy.deepcopy(before["provenance"]), "changes": [],
                       "generated_ids": [], "locked_changes": [], "critical_net_changes": []}
            return after_geom, out_hashes, payload

        def fake_sch_cmd(cmd, **_kw):
            out_p = Path(cmd[cmd.index("--output") + 1])
            if out_p.name == "erc-copy.raw.json":
                return 2, "", "staged ERC boom\n", 0.0
            if "erc" in cmd:
                out_p.write_text('{"violations": []}', encoding="utf-8")
            else:
                out_p.write_text('<export version="E"><components/><nets/></export>', encoding="utf-8")
            return 0, "", "", 0.0

        def forbid_facts(*_a, **_kw):
            raise AssertionError("board_facts/acceptance_gate must not run after schematic check failure")

        with mock.patch.object(pcb_build, "extract_source", side_effect=fake_extract), \
                mock.patch.object(pcb_build, "apply_and_verify", side_effect=fake_apply), \
                mock.patch.object(pcb_build, "_new_parity", side_effect=AssertionError("_new_parity must not run")), \
                mock.patch.object(edit, "run_cmd", side_effect=fake_sch_cmd), \
                mock.patch.object(edit, "board_facts", side_effect=forbid_facts), \
                mock.patch.object(edit, "acceptance_gate", side_effect=forbid_facts), \
                self.assertRaises(BuildError) as raised:
            build(run, "e1", spec, continue_edit=True)

        self.assertEqual(raised.exception.path, "/drc/schematic_parity")
        self.assertIn("staged ERC boom", raised.exception.reason)
        self.assertEqual(copy_board.read_bytes(), prior_board)
        self.assertEqual(report_path.read_bytes(), prior_report)
        self.assertEqual((nested / "drc-candidate.raw.json").read_bytes(), prior_drc)

        # Valid parity 0 still passes through when edit_check produces copy DRC evidence.
        clean_rep = {"acceptance": {"blocking": [], "diagnostics": {}},
                     "drc": {"work": {"parity": 0}, "copy": {"parity": 0}, "regressions": []}}
        with mock.patch.object(pcb_build, "extract_source", side_effect=fake_extract), \
                mock.patch.object(pcb_build, "apply_and_verify", side_effect=fake_apply), \
                mock.patch.object(pcb_build, "_new_parity", return_value=[]) as parity_mock, \
                mock.patch.object(edit, "edit_check", return_value=clean_rep):
            built = build(run, "e1", spec, continue_edit=True)
        parity_mock.assert_called_once()
        self.assertTrue(built.result["ok"])


# --------------------------------------------------------------------------
# KiCad: a 40 x 30 mm two-layer board
# --------------------------------------------------------------------------

PRO = json.dumps({"board": {"design_settings": {"rules": {"min_hole_clearance": 0.25}}},
                  "meta": {"filename": "p.kicad_pro", "version": 3}})


def keepout(n, x0, y0, x1, y1):
    return (f'(zone (net 0) (net_name "") (layer "F.Cu") (uuid "{uid(n)}") (hatch edge 0.5) '
            '(connect_pads (clearance 0)) (min_thickness 0.25) (filled_areas_thickness no) '
            '(keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) '
            '(footprints allowed)) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) '
            f'(polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))))')


def small_zone(n, net, layer, x0, y0, x1, y1):
    """kzone's copper zone with its own rectangular outline (kzone's covers the whole board)."""
    return kzone(n, net, layer, [(x0, y0, x1, y1)]).replace(
        "(polygon (pts (xy -5 -5) (xy 45 -5) (xy 45 35) (xy -5 35)))",
        f"(polygon (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1})))")


def unfilled(n, layers, *corners):
    return re.sub(r"\(filled_polygon.*", ")", small_zone(n, "GND", "F.Cu", *corners)).replace('(layer "F.Cu")', layers)


# R1/R2 joined on net A; R3 unrouted; a dangling segment; arcs 0x104 and 0x105 (locked) on net B; a GND via
# and GND zone on B.Cu; a small GND zone on F.Cu; board keepouts 0x200/0x201 on F.Cu; unfilled zones on F.Mask
# (0x109) and on F.Cu with F.Mask (0x10a). kfp(n) has UUID 0x10000 + 16 n, its pads +8/+9.
BOARD = kboard(kfp(1, "R1", 10, 10), kfp(2, "R2", 20, 10), kfp(3, "R3", 30, 15),
               kseg(0x100, "A", 10.5, 10, 10.5, 7), kseg(0x101, "A", 10.5, 7, 20.5, 7),
               kseg(0x102, "A", 20.5, 7, 20.5, 10), kseg(0x103, "A", 30, 5, 34, 5),
               karc(0x104, "B", (5, 20), (7, 18), (9, 20)),
               karc(0x105, "B", (5, 25), (7, 23), (9, 25)).replace("(width 0.2)", "(width 0.2) (locked yes)"),
               kvia(0x106, "GND", 34, 10), kzone(0x107, "GND", "B.Cu", [(1, 1, 26, 29)]),
               small_zone(0x108, "GND", "F.Cu", 34, 24, 38, 28), unfilled(0x109, '(layer "F.Mask")', 20, 24, 22, 27),
               unfilled(0x10a, '(layers "F.Cu" "F.Mask")', 23, 24, 25, 27),
               keepout(0x200, 14, 20, 18, 23), keepout(0x201, 14, 24, 18, 28))
R1, R3, R3_PAD1, R3_PAD2 = uid(0x10010), uid(0x10030), uid(0x10038), uid(0x10039)
L_SHAPE = {"outer": [[12, 24], [18, 24], [18, 28], [15, 28], [12, 28]], "holes": [square(13, 25, 14, 26)]}


def annulus(x, y, diameter, drill, n=32):
    """Hand-made via copper: 32-gons on both circles, inside KiCad's 0.005 mm tessellation error."""
    def circle(r):
        return [[round(x + r * math.cos(2 * math.pi * k / n), 6), round(y + r * math.sin(2 * math.pi * k / n), 6)]
                for k in range(n)]
    return [{"outer": circle(diameter / 2), "holes": [circle(drill / 2)]}]


NEW_SEGMENT = {"net": "A", "layer": "F.Cu", "kind": "segment", "start": [20.5, 10], "end": [20.5, 13], "width": 0.2}
NEW_VIA = {"net": "A", "pos": [20.5, 13], "kind": "through", "layers": ["F.Cu", "B.Cu"], "diameter": 0.6,
           "drill": 0.3, "copper": {"F.Cu": annulus(20.5, 13, 0.6, 0.3), "B.Cu": annulus(20.5, 13, 0.6, 0.3)}}
# Every operation kind. R3's reference text comes before R3's placement in the array: phase order still
# moves R3 first, so the text ends where requested.
FULL = [{"op": "track_net", "id": uid(0x105), "net": "GND"},
        {"op": "reference_text", "id": R3, "pos": [32, 19], "rotation": 90},
        {"op": "remove", "id": uid(0x103)}, {"op": "remove", "id": uid(0x108)},
        {"op": "placement", "id": R3, "value": [32, 17, 90, "B"]},
        {"op": "reference_text", "id": R1, "pos": [10, 12.5], "rotation": 0},
        {"op": "rule_area_translate", "id": uid(0x200), "offset": [1, -0.5]},
        {"op": "rule_area_replace", "id": uid(0x201), "outline": [L_SHAPE]},
        {"op": "pad_net", "id": R3_PAD2, "net": "NEW"},
        {"op": "add_segment", "item": NEW_SEGMENT}, {"op": "add_via", "item": NEW_VIA},
        {"op": "refill"}]


# A rounded corner on net B whose coordinates lose a nanometre when they are truncated (8.12 mm: 8119999 nm).
CORNER = [{"op": "add_segment", "item": {"net": "B", "layer": "F.Cu", "width": 0.2, **item}} for item in (
    {"kind": "segment", "start": [4.06, 16.06], "end": [8.12, 16.06]},
    {"kind": "arc", "start": [8.12, 16.06], "mid": [8.296777, 16.133223], "end": [8.37, 16.31]},
    {"kind": "segment", "start": [8.37, 16.31], "end": [8.37, 16.72]})]


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadBuildTest(unittest.TestCase):
    """Real extraction, execution and kai edit check: invalid, stale, full, continued, blocked and applied."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        runs = Path(cls.tmp.name)
        project = {"p.kicad_pcb": BOARD, "p.kicad_pro": PRO}
        cls.outcome = {}
        try:
            with mock.patch.object(runmod, "RUNS", runs):
                cls.run_dir = kicad_run(runs, "20260101-000000-p8", project, project)
                (cls.run_dir / "critical-nets.json").write_text(json.dumps({"nets": {"A": {}}}))
                run = Run(cls.run_dir)
                work = run.project_files()["pcb"]
                cls.work_bytes = work.read_bytes()
                cls.tree_before = tree(cls.run_dir)

                def bound(ops, board=work, new_nets=()):
                    spec = delta(ops, new_nets)
                    spec["input_hashes"] = pcb_io.input_hashes(Run(cls.run_dir), board)
                    return spec

                def attempt(name, *args, **kw):
                    try:
                        cls.outcome[name] = build(Run(cls.run_dir), *args, **kw)
                    except (ContractError, SystemExit) as exc:
                        cls.outcome[name] = exc

                attempt("typo", "bad", bound([{"op": "track_net", "id": uid(0x105), "net": "TYPO"}]))
                attempt("conflict", "bad", bound([{"op": "remove", "id": uid(0x103)},
                                                  {"op": "track_net", "id": uid(0x103), "net": "B"}]))
                cls.tree_after_invalid = tree(cls.run_dir)
                attempt("full", "full", bound(FULL, new_nets=["NEW"]))
                copy_board = cls.run_dir / "scratch/edit/full/proj/p.kicad_pcb"
                cls.copy_after_full = copy_board.read_bytes()
                cls.work_after_full = work.read_bytes()
                text = [{"op": "reference_text", "id": R1, "pos": [10, 13], "rotation": 0}]
                again = bound(text, copy_board)
                attempt("continued", "full", again, continue_edit=True)
                cls.copy_after_continue = copy_board.read_bytes()
                attempt("reused", "full", again, continue_edit=True)
                cls.copy_after_reuse = copy_board.read_bytes()
                attempt("off", "off", bound([{"op": "add_segment", "item": dict(
                    NEW_SEGMENT, start=[38, 5], end=[45, 5])}]))
                cls.off_apply = apply_edit(cls.run_dir, "off")
                with mock.patch.object(acceptance, "run_drc", side_effect=acceptance.run_drc) as cls.strict_drcs:
                    attempt("arcs", "arcs", bound(CORNER), strict=True)
                cls.work_after_off = work.read_bytes()
                cls.applied = apply_edit(cls.run_dir, "full")
                cls.work_after_apply = work.read_bytes()
                attempt("after_apply", "full", bound(text, copy_board), continue_edit=True)
        finally:
            core.set_active_run(None)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def build_of(self, name):
        result = self.outcome[name]
        self.assertNotIsInstance(result, BaseException, repr(result))
        return result

    def test_invalid_specs_fail_before_anything_is_written(self):
        for name, path in (("typo", "/operations/0/net"), ("conflict", "/operations/1/id")):
            with self.subTest(name=name):
                self.assertIsInstance(self.outcome[name], ContractError)
                self.assertEqual(self.outcome[name].path, path)
        self.assertEqual([k for k in changed(self.tree_before, self.tree_after_invalid) if not k.startswith("tmp/")],
                         [])

    def test_full_delta_changes_exactly_the_requested_items(self):
        b = self.build_of("full")
        validate_result(b.result, delta_source=b.source)
        data = b.result["data"]
        generated = data["generated_ids"]
        self.assertEqual(len(generated), 2)
        expected = {uid(0x103), uid(0x105), R1, R3, R3_PAD1, R3_PAD2, uid(0x107), uid(0x108), uid(0x10a), uid(0x200),
                    uid(0x201), *generated}
        self.assertEqual({c["id"] for c in data["changes"]}, expected)
        change = {c["id"]: c for c in data["changes"]}
        self.assertIsNone(change[uid(0x103)]["after"])
        self.assertIsNone(change[uid(0x108)]["after"])
        self.assertEqual(change[uid(0x105)]["after"]["net"], "GND")
        self.assertEqual((change[R3]["after"]["pos"], change[R3]["after"]["rotation"], change[R3]["after"]["side"]),
                         ([32, 17], 90, "B"))
        self.assertEqual(change[R3]["after"]["reference_text"]["pos"], [32, 19])  # placed first, then the text
        self.assertEqual(change[R1]["after"]["reference_text"]["pos"], [10, 12.5])
        self.assertEqual(change[R3_PAD2]["after"]["net"], "NEW")
        self.assertEqual(data["locked_changes"], [uid(0x105)])
        self.assertEqual(set(data["critical_net_changes"]), {uid(0x103), R3_PAD1, *generated})
        arc = next(t for t in b.source["tracks"] if t["id"] == uid(0x104))
        self.assertNotIn(arc["id"], change)  # the untouched arc is preserved exactly
        self.assertEqual(json.loads((b.record / "result.json").read_text(encoding="utf-8")), b.result)
        self.assertEqual(b.record, self.run_dir / "scratch/edit/full/kai-pcb-build/001")

    def test_a_refill_leaves_the_fills_of_technical_layers_as_saved(self):
        """No change reports them. 0x10a has copper too, whose fill is reported."""
        change, = (c for c in self.build_of("full").result["data"]["changes"] if c["id"] == uid(0x10a))
        self.assertEqual((change["before"]["fills"]["saved"], change["after"]["layers"]), ({"F.Cu": []}, ["F.Cu"]))
        self.assertEqual(len(change["after"]["fills"]["saved"]["F.Cu"]), 1)
        filled = set(re.findall(rb'\(filled_polygon\s+\(layer "([^"]+)"\)', self.copy_after_full))
        self.assertEqual(filled, {b"F.Cu", b"B.Cu"})

    def test_full_delta_runs_the_edit_check_on_the_copy_only(self):
        b = self.build_of("full")
        self.assertEqual(self.work_after_full, self.work_bytes)
        report = json.loads((self.run_dir / "reports/edit-full.json").read_text(encoding="utf-8"))
        self.assertEqual(report["acceptance"], b.edit_report["acceptance"])
        self.assertEqual(b.blocking, [])
        self.assertEqual(report["files"]["changed"], ["proj/p.kicad_pcb"])
        self.assertEqual([m["ref"] for m in report["pcb"]["footprints"]["moved"]], ["R3"])
        self.assertIn("NEW", report["pcb"]["nets"]["added"])
        self.assertTrue(any("board-only" in w for w in b.result["warnings"]))

    def test_continuation_is_bound_to_the_copy_it_was_written_for(self):
        b = self.build_of("continued")
        self.assertEqual([c["id"] for c in b.result["data"]["changes"]], [R1])
        self.assertEqual(b.result["parameters"]["board"], "edit:full")
        self.assertNotEqual(self.copy_after_continue, self.copy_after_full)
        self.assertIsInstance(self.outcome["reused"], pcb_io.PCBIOError)
        self.assertEqual(self.outcome["reused"].path, "/input_hashes/board")
        self.assertEqual(self.copy_after_reuse, self.copy_after_continue)
        self.assertEqual(b.record.name, "002")

    def test_a_blocked_copy_is_reported_and_never_applied(self):
        b = self.build_of("off")
        self.assertTrue(any("copper outside the board outline" in r for r in b.blocking), b.blocking)
        self.assertTrue(any("acceptance gate blocks" in w for w in b.result["warnings"]))
        entry, err = self.off_apply
        self.assertIsNone(entry)
        self.assertIn("acceptance gate refuses", err)
        self.assertEqual(self.work_after_off, self.work_bytes)

    def test_arcs_are_built_and_every_coordinate_is_the_requested_nanometre(self):
        b = self.build_of("arcs")
        added = {c["after"]["id"]: c["after"] for c in b.result["data"]["changes"] if c["before"] is None}
        self.assertEqual(len(added), 3)
        self.assertEqual(set(added), set(b.result["data"]["generated_ids"]))
        built = {tuple(item["start"]): item for item in added.values()}  # the identifiers are random and sorted
        for op in CORNER:
            item = built[tuple(op["item"]["start"])]
            self.assertEqual({k: item[k] for k in op["item"]}, op["item"])

    def test_a_strict_build_is_the_strict_edit_check_and_uses_the_stored_drc_of_work(self):
        b = self.build_of("arcs")
        self.assertTrue(b.result["parameters"]["strict"])
        self.assertTrue(b.edit_report["strict"]["enabled"])
        self.assertEqual({r["violation"]["type"] for r in b.edit_report["strict"]["reasons"] if "violation" in r},
                         {"track_dangling", "unconnected_items"})  # the corner joins nothing
        self.assertEqual([c.args[2] for c in self.strict_drcs.call_args_list], ["candidate"])  # work's is not run again

    def test_only_the_separate_approved_apply_changes_work(self):
        entry, err = self.applied
        self.assertIsNotNone(entry, err)
        self.assertEqual(self.work_after_apply, self.copy_after_continue)
        self.assertIsInstance(self.outcome["after_apply"], SystemExit)  # an applied copy is never continued


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadBuildUndoTest(TempRuns, unittest.TestCase):
    """Real extraction and execution; kai edit's check replaced to show writes, refusals and undo."""
    CLEAN = {"acceptance": {"blocking": [], "diagnostics": {}},
             "drc": {"work": {"parity": 0}, "copy": {"parity": 0}, "regressions": []}}
    OPS = [{"op": "track_net", "id": uid(0x105), "net": "GND"}]

    def check(self, run, report=None, fail=False, rep=None, files=None):
        """kai edit's check replaced: writes `report` and `files` ({path below reports/: JSON}) as it would."""
        def edit_check(_run, label):
            if report is not None:
                core.write_json(run.reports / f"edit-{label}.json", report)
            for rel, content in (files or {}).items():
                core.write_json(run.reports / rel, content)
            if fail:
                raise RuntimeError("check crashed")
            return copy.deepcopy(rep or self.CLEAN)
        return mock.patch.object(edit, "edit_check", side_effect=edit_check)

    def test_writes_stay_in_the_edit_copy_and_tmp(self):
        run = self.make_run()
        before = tree(run.path)
        with self.check(run):
            b = build(run, "w", self.bound(run, self.OPS))
        self.assertTrue(all(k.startswith(("scratch/edit/w/", "scratch/operations/", "tmp/"))
                            for k in changed(before, tree(run.path))))
        self.assertEqual(sorted(p.name for p in b.record.iterdir()), ["delta.json", "result.json"])
        self.assertEqual(list((run.path / "tmp").iterdir()), [])  # the private tmp/ folder is gone

    def test_checked_stage_is_durable_before_terminal_build_publication(self):
        run = self.make_run()
        observed = []
        checked_hashes = []

        def interrupt_publication(*args):
            checked_hashes.append(pcb_io.input_hashes(run, pcb_io.resolve_board(run, "edit:receipt")))
            observed.extend(core.read_json(path) for path in
                            (run.path / "scratch" / "operations").glob("*/operation.json"))
            raise RuntimeError("publication interrupted")

        with self.check(run), mock.patch.object(pcb_build, "_record", side_effect=interrupt_publication), \
                self.assertRaisesRegex(RuntimeError, "publication interrupted"):
            build(run, "receipt", self.bound(run, self.OPS))

        self.assertEqual(len(observed), 1, "a checked edit needs stage evidence before its final build record")
        receipt = observed[0]
        self.assertIsNone(receipt["terminal"], "a completed inner check is not a completed operation")
        verification = next(stage for stage in receipt["stages"] if stage["name"] == "verification")
        self.assertEqual(verification["outcome"], "completed")
        self.assertEqual(verification["checked_hashes"], checked_hashes[0])
        self.assertEqual(receipt["stages"][-1]["name"], "publication")
        self.assertEqual(receipt["stages"][-1]["outcome"], "running")
        self.assertFalse((run.path / "scratch" / "edit" / "receipt").exists())
        self.assertTrue(list((run.path / "scratch" / "operations").glob("*/operation.json")),
                        "rollback must not remove the operation's recovery evidence")

    def test_check_cannot_publish_success_for_a_different_board(self):
        run = self.make_run()

        def change_during_check(_run, label):
            board = pcb_io.resolve_board(run, f"edit:{label}")
            board.write_bytes(board.read_bytes() + b"\n")
            return copy.deepcopy(self.CLEAN)

        with mock.patch.object(edit, "edit_check", side_effect=change_during_check), \
                self.assertRaises(BuildError):
            build(run, "changed-check", self.bound(run, self.OPS))
        receipt = core.read_json(next((run.path / "scratch" / "operations").glob("*/operation.json")))
        self.assertEqual(receipt["terminal"]["outcome"], "failed")

    def test_execution_success_does_not_imply_check_success_or_adoption(self):
        run = self.make_run()
        report = copy.deepcopy(self.CLEAN)
        report["acceptance"]["blocking"] = ["unsafe copy"]
        report["drc"]["regressions"] = ["new clearance violation"]
        with self.check(run, rep=report):
            built = build(run, "blocked-receipt", self.bound(run, self.OPS))
        self.assertTrue(built.result["ok"])
        reference = built.result["parameters"]["operation"]
        receipt = core.read_json(run.path / reference["path"])
        self.assertEqual(receipt["terminal"]["outcome"], "completed")
        outcomes = receipt["terminal"]["outcomes"]
        self.assertEqual(outcomes["execution"], "completed")
        self.assertTrue(outcomes["checks"]["completed"])
        self.assertEqual(outcomes["checks"]["blocking"], ["unsafe copy"])
        self.assertEqual(outcomes["checks"]["regressions"], ["new clearance violation"])
        self.assertEqual(outcomes["adoption"]["status"], "blocked")
        self.assertFalse(outcomes["adoption"]["eligible_without_approval"])

    def test_post_record_failure_restores_continued_copy_and_prior_records(self):
        run = self.make_run()
        with self.check(run, report={"n": 1}):
            first = build(run, "record-undo", self.bound(run, self.OPS))
        copy_board = run.path / "scratch/edit/record-undo/proj/p.kicad_pcb"
        report = run.reports / "edit-record-undo.json"
        before_board, before_report = copy_board.read_bytes(), report.read_bytes()
        before_records = tree(first.record.parent)
        spec = self.bound(run, [{"op": "remove", "id": uid(0x103)}], copy_board)
        artifact = pcb_build.operation_context.Operation.artifact

        def failed_receipt_artifact(operation, path):
            path = Path(path)
            if path.name == "result.json" and path.parent.name == "002":
                raise OSError("new record receipt interrupted")
            return artifact(operation, path)

        with self.check(run, report={"n": 2}), \
                mock.patch.object(pcb_build.operation_context.Operation, "artifact", failed_receipt_artifact), \
                self.assertRaisesRegex(OSError, "new record receipt interrupted"):
            build(run, "record-undo", spec, continue_edit=True)
        self.assertEqual(copy_board.read_bytes(), before_board)
        self.assertEqual(report.read_bytes(), before_report)
        self.assertEqual(tree(first.record.parent), before_records,
                         "rollback must preserve only the records describing retained copies")

    def test_a_failing_check_deletes_a_fresh_copy(self):
        run = self.make_run()
        with self.check(run, report={"n": 1}, fail=True, files={"edit-f/facts-copy.json": {"n": 1}}), \
                self.assertRaises(RuntimeError):
            build(run, "f", self.bound(run, self.OPS))
        self.assertFalse((run.path / "scratch/edit/f").exists())
        self.assertFalse((run.reports / "edit-f.json").exists())
        self.assertFalse((run.reports / "edit-f").exists())
        self.assertEqual(run.project_files()["pcb"].read_text(encoding="utf-8"), BOARD)

    def test_a_failing_check_restores_a_continued_copy_and_its_report(self):
        run = self.make_run()
        with self.check(run, report={"n": 1}, files={"edit-c/facts-copy.json": {"n": 1}}):
            first = build(run, "c", self.bound(run, self.OPS))
        copy_board, nested = run.path / "scratch/edit/c/proj/p.kicad_pcb", run.reports / "edit-c"
        board, report = copy_board.read_bytes(), (run.reports / "edit-c.json").read_bytes()
        facts = (nested / "facts-copy.json").read_bytes()
        spec = self.bound(run, [{"op": "remove", "id": uid(0x103)}], copy_board)
        failed = {"edit-c/facts-copy.json": {"n": 2}, "edit-c/drc-candidate.raw.json": {"n": 2}}
        with self.check(run, report={"n": 2}, fail=True, files=failed), self.assertRaises(RuntimeError):
            build(run, "c", spec, continue_edit=True)
        self.assertEqual(copy_board.read_bytes(), board)
        self.assertEqual((run.reports / "edit-c.json").read_bytes(), report)
        self.assertEqual(sorted(p.name for p in nested.iterdir()), ["facts-copy.json"])  # the failed check's go
        self.assertEqual((nested / "facts-copy.json").read_bytes(), facts)
        self.assertEqual([p.name for p in first.record.parent.iterdir()], ["001"])

    def test_pad_net_changes_refuse_parity_diagnostics_work_does_not_have(self):
        run = self.make_run()
        on_pad1, on_pad2 = entry("net_conflict", "error", (0x10038,)), entry("net_conflict", "error", (0x10039,))

        def work_drc(*parity):  # work's own DRC, as kicad-cli writes it
            def run_drc(_pcb, out_dir, label):
                core.write_json(out_dir / f"drc-{label}.raw.json", drc_report(parity=parity))
                return {}
            return mock.patch.object(kai_board, "run_drc", side_effect=run_drc)

        def copy_drc(label, *parity):
            return {f"edit-{label}/drc-candidate.raw.json": drc_report(parity=parity)}

        spec = [{"op": "pad_net", "id": R3_PAD2, "net": "A"}]
        # one mismatch repaired, another made: one parity diagnostic on either side, of different identity
        with self.check(run, files=copy_drc("p", on_pad2)), work_drc(on_pad1), \
                self.assertRaises(BuildError) as raised:
            build(run, "p", self.bound(run, spec))
        self.assertEqual(raised.exception.path, "/drc/schematic_parity")
        self.assertIn(R3_PAD2, raised.exception.reason)
        self.assertFalse((run.path / "scratch/edit/p").exists())
        with self.check(run, files=copy_drc("q", on_pad1)), work_drc(on_pad1):  # work's diagnostics only
            build(run, "q", self.bound(run, spec))
        with self.check(run, files=copy_drc("r", on_pad2)), work_drc(on_pad1):  # no pad-net change: the gate's
            build(run, "r", self.bound(run, self.OPS))

    def test_links_are_compared_with_the_board_they_are_added_to(self):
        """A mismatch that an earlier edit of the copy left there does not refuse a link; one that is new does."""
        run = self.make_run()
        with self.check(run):
            build(run, "k", self.bound(run, self.OPS))
        copy_board = run.path / "scratch/edit/k/proj/p.kicad_pcb"
        without_links = copy_board.read_bytes()
        earlier, new = entry("net_conflict", "error", (0x10038,)), entry("net_conflict", "error", (0x10039,))
        checked = []

        def run_drc(pcb, out_dir, label):
            checked.append(pcb.read_bytes())
            core.write_json(out_dir / f"drc-{label}.raw.json", drc_report(parity=[earlier]))
            return {}

        spec = self.bound(run, [{"op": "footprint_link", "id": R3, "path": f"/{uid(0xA01)}", "sheetname": "/",
                                 "sheetfile": "p.kicad_sch"}], copy_board)
        for found, refused in (([earlier, new], True), ([earlier], False)):
            files = {"edit-k/drc-candidate.raw.json": drc_report(parity=found)}
            with self.subTest(refused=refused), self.check(run, files=files), \
                    mock.patch.object(kai_board, "run_drc", side_effect=run_drc):
                if refused:
                    with self.assertRaises(BuildError) as raised:
                        build(run, "k", spec, continue_edit=True, sync_mode=True)
                    self.assertEqual(raised.exception.path, "/drc/schematic_parity")
                    self.assertEqual(copy_board.read_bytes(), without_links)
                else:
                    build(run, "k", spec, continue_edit=True, sync_mode=True)
                    self.assertNotEqual(copy_board.read_bytes(), without_links)
        self.assertNotEqual(without_links, run.project_files()["pcb"].read_bytes())
        self.assertEqual(checked, [without_links] * 2)

    def test_a_tmp_cleanup_failure_after_the_check_is_only_a_warning(self):
        run = self.make_run()
        real = core.remove_tree

        def remove_tree(path, root, *rest):
            if Path(path).name.startswith("pcb-build-"):
                raise PermissionError(13, "in use", str(path))
            return real(path, root, *rest)
        with self.check(run), mock.patch.object(core, "remove_tree", side_effect=remove_tree):
            b = build(run, "u", self.bound(run, self.OPS))
        self.assertTrue(any("not removed" in w for w in b.result["warnings"]), b.result["warnings"])
        self.assertEqual(json.loads((b.record / "result.json").read_text(encoding="utf-8")), b.result)
        self.assertNotEqual((run.path / "scratch/edit/u/proj/p.kicad_pcb").read_text(encoding="utf-8"), BOARD)
        self.assertTrue(any(p.name.startswith("pcb-build-") for p in (run.path / "tmp").iterdir()))

    def test_placements_carry_footprint_items_as_kicad_moves_them(self):
        run = self.make_run()
        r2 = uid(0x10020)
        # Neither touches other copper: KiCad gives a track the net of a pad it comes to touch when it saves.
        ops = [{"op": "placement", "id": r2, "value": [20, 10, 270, "F"]},  # turned in place, its text past 180
               {"op": "placement", "id": R3, "value": [31, 16, 30, "B"]}]  # flipped, turned and moved
        with self.check(run):
            b = build(run, "m", self.bound(run, ops))
        after = {c["id"]: c["after"] for c in b.result["data"]["changes"]}
        # y down, KiCad's angles counter-clockwise: local (x, y) lands at pos + R(rotation) (x, y; -y on B)
        pad2, pad3 = after[uid(0x10028)], after[R3_PAD1]
        self.assertLess(math.dist(pad2["pos"], [20, 10.5]), 2e-6, pad2["pos"])
        self.assertLess(math.dist(pad3["pos"], [31.433013, 15.75]), 2e-6, pad3["pos"])
        self.assertEqual((pad2["layers"], pad3["layers"]), (["F.Cu"], ["B.Cu"]))
        text2, text3 = after[r2]["reference_text"], after[R3]["reference_text"]
        self.assertLess(math.dist(text2["pos"], [21, 10]), 2e-6, text2["pos"])
        self.assertAlmostEqual(text2["rotation"] % 360, 270)
        self.assertLess(math.dist(text3["pos"], [31.5, 16.866025]), 2e-6, text3["pos"])
        self.assertEqual(text3["layer"], "B.SilkS")

    def test_changes_made_during_a_build_are_never_overwritten(self):
        run = self.make_run()
        real = pcb_build.verify_changes

        def touching(path):
            def verify(*args):
                path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
                return real(*args)
            return mock.patch.object(pcb_build, "verify_changes", side_effect=verify)

        with self.check(run) as check, touching(run.project_files()["pcb"]), self.assertRaises(BuildError) as raised:
            build(run, "s", self.bound(run, self.OPS))
        self.assertEqual(raised.exception.path, "/work")  # work/ changed after the copy was prepared
        self.assertFalse((run.path / "scratch/edit/s").exists())
        check.assert_not_called()
        edit.edit_prepare(run, "t")
        copy_board = run.path / "scratch/edit/t/proj/p.kicad_pcb"
        spec = self.bound(run, self.OPS, copy_board)
        edited = copy_board.read_text(encoding="utf-8") + "\n"
        with self.check(run) as check, touching(copy_board), self.assertRaises(pcb_io.PCBIOError) as raised:
            build(run, "t", spec, continue_edit=True)
        self.assertEqual(raised.exception.path, "/input_hashes/board")  # the copy changed: not replaced
        self.assertEqual(copy_board.read_text(encoding="utf-8"), edited)
        check.assert_not_called()

    def test_a_kicad_failure_replaces_nothing(self):
        run = self.make_run()
        real = core.run_cmd

        def run_cmd(cmd, **kw):
            if any(str(c).endswith("pcb_delta_ops.py") for c in cmd):
                return 2, "", "pcb-delta: DeltaError: synthetic failure", 0.1
            return real(cmd, **kw)
        with self.check(run) as check, mock.patch.object(core, "run_cmd", side_effect=run_cmd), \
                self.assertRaises(BuildError) as raised:
            build(run, "k", self.bound(run, self.OPS))
        self.assertEqual(raised.exception.path, "/execution")
        self.assertIn("synthetic failure", raised.exception.reason)
        check.assert_not_called()
        self.assertFalse((run.path / "scratch/edit/k").exists())
        self.assertEqual(run.project_files()["pcb"].read_text(encoding="utf-8"), BOARD)


if __name__ == "__main__":
    unittest.main()
