"""Canonical KiCad bridge: synthetic geometry, input preservation and failures."""
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from shapely.geometry import Polygon

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, pcb_io, pcb_snapshot, run as run_module
from kai.board import FACTS_SCHEMA, board_facts
from kai.board_findings import rule_areas
from kai.pcb_contract import ContractError, validate_geometry, validate_result
from kai.run import Run
from pcb_fixture_support import make_run, uid


KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()


def area(polys):
    def ring(points):
        return abs(sum(a[0] * b[1] - b[0] * a[1]
                       for a, b in zip(points, points[1:] + points[:1]))) / 2
    return sum(ring(p["outer"]) - sum(ring(h) for h in p["holes"]) for p in polys)


class SnapshotBoundaryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patch = mock.patch.object(run_module, "RUNS", self.root / "runs")
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, core._active_run)
        self.fixture_run = Run(make_run(self.root / "runs" / "fixture"))

    def test_native_errors_and_timeout_are_not_success_shaped(self):
        for rc, expected in ((1, "error"), (124, "timed_out")):
            with self.subTest(rc=rc), mock.patch.object(core, "run_cmd", return_value=(rc, "", "failure", 0.1)):
                snap = pcb_snapshot.snapshot(self.fixture_run)
                self.assertEqual(snap.result["completeness"], expected)
                self.assertFalse(snap.result["ok"])
                self.assertIsNone(snap.result["data"])
                self.assertIsNone(snap.geometry_path)
                self.assertFalse((snap.output_dir / "geometry.json").exists())
                validate_result(json.loads((snap.output_dir / "result.json").read_text()))

    def test_invalid_requests_and_stale_inputs_launch_nothing(self):
        bad = ({"fills": "unknown"}, {"tolerance": float("nan")}, {"tolerance": 10**1000},
               {"tolerance": 0}, {"timeout": float("inf")}, {"simulated_removals": [uid(10)[:8]]},
               {"fills": "both", "simulated_removals": [uid(10), uid(10)]},
               {"simulated_removals": [uid(10)]},
               {"expected_hashes": {"board": "0" * 64, "project": None, "rules": None}})
        with mock.patch.object(core, "run_cmd") as launch:
            for kwargs in bad:
                with self.subTest(kwargs=kwargs), self.assertRaises(ContractError):
                    pcb_snapshot.snapshot(self.fixture_run, **kwargs)
            launch.assert_not_called()

    def test_execution_is_materialized_and_does_not_accept_changed_inputs(self):
        source = self.fixture_run.project_files()["pcb"]
        before = pcb_io.input_hashes(self.fixture_run, source)

        def execute(cmd, **kw):
            native_input = Path(cmd[cmd.index("--board") + 1])
            self.assertTrue(native_input.is_relative_to(self.fixture_run.path / "scratch" / "pcb"))
            self.assertEqual(pcb_io.input_hashes(self.fixture_run, native_input), before)
            self.assertTrue(Path(kw["env"]["TEMP"]).is_relative_to(self.fixture_run.path / "tmp"))
            source.write_text(source.read_text() + "\n", encoding="utf-8")
            return 0, "", "", 0.1

        with mock.patch.object(core, "run_cmd", side_effect=execute):
            snap = pcb_snapshot.snapshot(self.fixture_run, selector="work")
        self.assertEqual(snap.result["completeness"], "error")
        self.assertIn("stale", snap.result["errors"][0]["reason"])

    def test_snapshot_temp_dir_cleaned_and_cleanup_errors_preserve_primary_error(self):
        tmp_root = self.fixture_run.path / "tmp"
        source = self.fixture_run.project_files()["pcb"]
        hashes = pcb_io.input_hashes(self.fixture_run, source)

        def snapshot_temps():
            return sorted(p.name for p in tmp_root.glob("pcb-snapshot-*")) if tmp_root.exists() else []

        def fake_success(cmd, **kw):
            out_path = Path(cmd[cmd.index("--out") + 1])
            out_path.write_text(json.dumps({
                "schema": "kai.pcb-geometry/1",
                "provenance": {
                    "input_hashes": hashes, "kicad_version": "10.0.0",
                    "tolerance": 0.005, "fill_mode": "saved", "simulated_removals": [],
                },
                "units": "mm",
                "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
                "layers": ["F.Cu", "B.Cu"], "nets": [""],
                "outline": [{"outer": [[0, 0], [10, 0], [10, 10], [0, 10]], "holes": []}],
                "footprints": [], "pads": [], "tracks": [], "vias": [], "zones": [], "unsupported": [],
            }), encoding="utf-8")
            return 0, "", "", 0.05

        def fake_rc_error(cmd, **kw):
            return 1, "", "extractor failed", 0.05

        def fake_os_error(cmd, **kw):
            raise OSError("extractor exploded")

        def fake_runtime_error(cmd, **kw):
            raise RuntimeError("unexpected boom")

        # Success, rc failure, caught exception, and uncaught exception all leave tmp/pcb-snapshot-* unchanged.
        for name, side_effect, expect_exc in (
            ("success", fake_success, None),
            ("rc_failure", fake_rc_error, None),
            ("caught_exception", fake_os_error, None),
            ("uncaught_exception", fake_runtime_error, RuntimeError),
        ):
            with self.subTest(path=name):
                before = snapshot_temps()
                with mock.patch.object(core, "run_cmd", side_effect=side_effect):
                    if expect_exc:
                        with self.assertRaisesRegex(expect_exc, "unexpected boom"):
                            pcb_snapshot.snapshot(self.fixture_run)
                    else:
                        snap = pcb_snapshot.snapshot(self.fixture_run)
                        self.assertEqual(snap.result["ok"], name == "success")
                self.assertEqual(snapshot_temps(), before)

        # Injected cleanup failure does not mask primary errors and warns on success.
        with self.subTest(cleanup_failure="on_rc_failure"), \
                mock.patch.object(core, "run_cmd", side_effect=fake_rc_error), \
                mock.patch.object(core, "remove_tree", side_effect=OSError("locked temp")):
            snap = pcb_snapshot.snapshot(self.fixture_run)
            self.assertEqual(snap.result["completeness"], "error")
            self.assertEqual(len(snap.result["errors"]), 1)
            self.assertIn("extractor failed", snap.result["errors"][0]["reason"])

        with self.subTest(cleanup_failure="on_uncaught_exception"), \
                mock.patch.object(core, "run_cmd", side_effect=fake_runtime_error), \
                mock.patch.object(core, "remove_tree", side_effect=OSError("locked temp")):
            with self.assertRaisesRegex(RuntimeError, "unexpected boom"):
                pcb_snapshot.snapshot(self.fixture_run)

        with self.subTest(cleanup_failure="on_success"), \
                mock.patch.object(core, "run_cmd", side_effect=fake_success), \
                mock.patch.object(core, "remove_tree", side_effect=OSError("locked temp")):
            snap = pcb_snapshot.snapshot(self.fixture_run)
            self.assertTrue(snap.result["ok"])
            self.assertTrue(any("locked temp" in w for w in snap.result["warnings"]))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class SnapshotGeometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        patch = mock.patch.object(run_module, "RUNS", cls.root / "runs")
        patch.start()
        cls.addClassCleanup(patch.stop)
        cls.addClassCleanup(core.set_active_run, core._active_run)
        cls.fixture_run = Run(make_run(cls.root / "runs" / "fixture"))
        cls.board = cls.fixture_run.project_files()["pcb"]
        cls.before = {p: p.read_bytes() for p in cls.board.parent.iterdir()}
        cls.snap = pcb_snapshot.snapshot(cls.fixture_run, fills="both")
        if not cls.snap.result["ok"]:
            raise AssertionError(json.dumps(cls.snap.result, indent=2))
        cls.geometry = cls.snap.result["data"]
        cls.pads = {p["id"]: p for p in cls.geometry["pads"]}

    def test_contract_outline_cutout_and_input_bytes(self):
        validate_geometry(self.geometry)
        validate_result(self.snap.result)
        self.assertEqual(self.snap.result["input_hashes"], self.geometry["provenance"]["input_hashes"])
        self.assertEqual(self.geometry["layers"], ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        self.assertEqual(area(self.geometry["outline"]), 900 - 16)
        self.assertEqual(len(self.geometry["outline"][0]["holes"]), 1)
        for path, content in self.before.items():
            self.assertEqual(path.read_bytes(), content)

    def test_pad_polygons_holes_duplicate_numbers_and_clearances(self):
        annular, slot, custom, npth = (self.pads[uid(n)] for n in (110, 111, 112, 113))
        self.assertEqual(annular["number"], slot["number"])
        self.assertNotEqual(annular["id"], slot["id"])
        for layer in self.geometry["layers"]:
            self.assertEqual(len(annular["copper"][layer][0]["holes"]), 1)
            self.assertAlmostEqual(area(annular["copper"][layer]), 2 * math.pi, delta=0.08)
        self.assertEqual(annular["clearance"], {"pad": 0.25, "footprint": 0.4})
        self.assertEqual(slot["clearance"], {"pad": None, "footprint": 0.4})
        self.assertEqual(custom["drill"], None)
        self.assertEqual(len(custom["copper"]["F.Cu"][0]["holes"]), 1)
        self.assertAlmostEqual(area(custom["copper"]["F.Cu"]), 12, delta=0.001)
        self.assertFalse(npth["plated"])
        self.assertEqual(npth["kind"], "np_thru_hole")
        self.assertTrue(all(not polygons for polygons in npth["copper"].values()))

    def test_rotated_slot_has_real_capsule_geometry(self):
        slot = self.pads[uid(111)]
        self.assertEqual(slot["drill"], {"shape": "slot", "pos": [8, 18], "size": [2, 1], "rotation": 45})
        hole = slot["copper"]["F.Cu"][0]["holes"][0]
        self.assertAlmostEqual(area([{"outer": hole, "holes": []}]), 1 + math.pi / 4, delta=0.04)
        xs, ys = [p[0] for p in hole], [p[1] for p in hole]
        self.assertAlmostEqual(max(xs) - min(xs), 1 + math.sqrt(0.5), delta=0.02)
        self.assertAlmostEqual(max(ys) - min(ys), 1 + math.sqrt(0.5), delta=0.02)
        # KiCad +45 degrees in the y-down board frame: slot slopes upwards.
        self.assertLess(sum((x - 8) * (y - 18) for x, y in hole), 0)

    def test_arcs_disconnected_tracks_via_spans_and_groups(self):
        tracks = {t["id"]: t for t in self.geometry["tracks"]}
        arc = tracks[uid(12)]
        self.assertEqual((arc["start"], arc["mid"], arc["end"]), ([5, 10], [7, 8], [9, 10]))
        self.assertAlmostEqual(arc["length"], 2 * math.pi, places=5)
        self.assertEqual([tracks[uid(n)]["length"] for n in (10, 11)], [3, 3])
        self.assertEqual(arc["group"], uid(400))
        self.assertTrue(arc["locked"])
        vias = {v["id"]: v for v in self.geometry["vias"]}
        self.assertEqual(vias[uid(20)]["layers"], self.geometry["layers"])
        self.assertEqual(vias[uid(21)]["layers"], ["F.Cu", "In1.Cu"])
        self.assertEqual(vias[uid(21)]["kind"], "blind_buried")
        for via in vias.values():
            self.assertEqual(set(via["copper"]), set(via["layers"]))
            self.assertTrue(all(len(p[0]["holes"]) == 1 for p in via["copper"].values()))
        fp = self.geometry["footprints"][0]
        self.assertEqual(fp["group"], uid(400))
        # Native courtyard caches are tolerance-inset: area error is bounded
        # by the 42 mm perimeter times the recorded 0.005 mm tolerance.
        self.assertAlmostEqual(area(fp["courtyards"]["F.CrtYd"]), 90, delta=0.21)

    def test_saved_and_refilled_zones_and_footprint_rule_area(self):
        zones = {z["id"]: z for z in self.geometry["zones"]}
        self.assertEqual(area(zones[uid(200)]["fills"]["saved"]["F.Cu"]), 8)
        self.assertEqual(len(zones[uid(200)]["fills"]["saved"]["F.Cu"]), 2)
        self.assertEqual(area(zones[uid(201)]["fills"]["saved"]["F.Cu"]), 8)
        self.assertNotEqual(zones[uid(200)]["fills"]["saved"], zones[uid(200)]["fills"]["refilled"])
        rule = zones[uid(120)]
        self.assertEqual(rule["footprint"], uid(100))
        self.assertTrue(rule["rule_area"])
        self.assertEqual(rule["rules"], {"tracks": True, "vias": True, "pads": False,
                                        "copperpour": True, "footprints": False})
        self.assertEqual(rule["fills"], {"saved": {}, "refilled": {}})

    def test_saved_original_and_refill_modes_preserve_inputs(self):
        for selector, mode in (("original", "saved"), ("work", "refill")):
            with self.subTest(selector=selector, mode=mode):
                source = pcb_io.resolve_board(self.fixture_run, selector)
                before = source.read_bytes()
                snap = pcb_snapshot.snapshot(self.fixture_run, selector, fills=mode)
                self.assertTrue(snap.result["ok"], snap.result["errors"])
                self.assertEqual(source.read_bytes(), before)
                for z in snap.result["data"]["zones"]:
                    self.assertIsNone(z["fills"]["refilled" if mode == "saved" else "saved"])

    def test_counterfactual_requires_exact_existing_ids_and_preserves_source(self):
        snap = pcb_snapshot.snapshot(self.fixture_run, fills="both", simulated_removals=[uid(10)])
        self.assertTrue(snap.result["ok"], snap.result["errors"])
        self.assertTrue(snap.result["parameters"]["counterfactual"])
        self.assertNotIn(uid(10), {t["id"] for t in snap.result["data"]["tracks"]})
        self.assertEqual(snap.result["data"]["provenance"]["simulated_removals"], [uid(10)])
        self.assertEqual(self.board.read_bytes(), self.before[self.board])
        failed = pcb_snapshot.snapshot(self.fixture_run, fills="refill", simulated_removals=[uid(999)])
        self.assertFalse(failed.result["ok"])
        self.assertIn("unknown track/via UUIDs", failed.result["errors"][0]["reason"])

    def fidelity_run(self, case):
        run = Run(make_run(self.root / "runs" / case))
        self.addCleanup(core.set_active_run, self.fixture_run.path)
        code = ("from pcb_fixture_support import build_fidelity_fixture; "
                f"build_fidelity_fixture({str(run.project_files()['pcb'])!r}, {case!r})")
        rc, _, err, _ = core.run_cmd([core.KICAD_PY, "-c", code], cwd=Path(__file__).parent, timeout=30)
        self.assertEqual(rc, 0, err)
        return run

    def test_refill_updates_removed_unused_pad_and_via_rings(self):
        run = self.fidelity_run("unused")
        for mode in ("refill", "saved", "both"):
            with self.subTest(mode=mode):
                snap = pcb_snapshot.snapshot(run, fills=mode)
                self.assertTrue(snap.result["ok"], snap.result["errors"])
                data = snap.result["data"]
                items = {p["id"]: p for p in data["pads"] + data["vias"]}
                for number in (110, 20):
                    item = items[uid(number)]
                    for layer in ("F.Cu", "In1.Cu"):
                        self.assertEqual(bool(item["copper"][layer]), mode != "saved")
                        states = item["copper_by_fill"]
                        if mode != "refill":
                            self.assertFalse(states["saved"][layer])
                        if mode != "saved":
                            self.assertTrue(states["refilled"][layer])
                    for layer in ("In2.Cu", "B.Cu"):
                        self.assertFalse(item["copper"][layer])

    def test_custom_layer_names_do_not_replace_canonical_ids(self):
        run = self.fidelity_run("aliases")
        snap = pcb_snapshot.snapshot(run, fills="both")
        self.assertTrue(snap.result["ok"], snap.result["errors"])
        data = snap.result["data"]
        self.assertEqual(data["layers"], ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        self.assertEqual({t["layer"] for t in data["tracks"]}, {"F.Cu"})
        self.assertEqual(set(data["pads"][0]["copper"]), set(data["layers"]))
        legacy = board_facts(run.project_files()["pcb"], snap.output_dir / "legacy.json")
        self.assertEqual(legacy["copper_layers"][:2], ["Top", "Ground"])
        self.assertEqual({t["layer"] for t in legacy["tracks"]}, {"Top"})

    def test_fine_courtyards_are_explicitly_incomplete(self):
        snap = pcb_snapshot.snapshot(self.fixture_run, tolerance=0.001)
        self.assertEqual(snap.result["completeness"], "incomplete", snap.result["errors"])
        self.assertIsNone(snap.result["data"])
        partial = snap.result["partial"]
        self.assertIn((uid(100), "courtyards"), {(u["id"], u["kind"]) for u in partial["unsupported"]})
        self.assertFalse(partial["footprints"][0]["courtyards"].get("F.CrtYd"))
        self.assertEqual(snap.geometry_path.name, "geometry.partial.json")
        with self.assertRaises(ContractError):
            validate_geometry(partial)

    def test_paste_only_pads_are_non_copper_not_unsupported(self):
        snap = pcb_snapshot.snapshot(self.fidelity_run("paste"), fills="refill")
        self.assertTrue(snap.result["ok"], snap.result["errors"] or snap.result["warnings"])
        data = snap.result["data"]
        pads = {p["id"]: p for p in data["non_copper_pads"]}
        for number, layer in ((500, "F.Paste"), (501, "B.Paste")):
            self.assertEqual(pads[uid(number)]["technical_layers"], [layer])
            self.assertEqual(pads[uid(number)]["footprint"], uid(100))
            self.assertEqual(pads[uid(number)]["copper"], {})
            self.assertEqual(pads[uid(number)]["layers"], [])
            self.assertFalse(pads[uid(number)]["plated"])
        self.assertEqual(len(data["pads"]), 4)

    def test_copper_shapes_and_text_include_holes_net_and_owner(self):
        snap = pcb_snapshot.snapshot(self.fidelity_run("graphics"), fills="refill")
        self.assertTrue(snap.result["ok"], snap.result["errors"] or snap.result["warnings"])
        graphics = {g["id"]: g for g in snap.result["data"]["copper_graphics"]}
        ring, polygon, label, board_text = (graphics[uid(i)] for i in (510, 511, 512, 513))
        self.assertEqual(ring["footprint"], uid(100))
        self.assertEqual(ring["layer"], "F.Cu")
        self.assertEqual(len(ring["polygons"][0]["holes"]), 1)
        self.assertAlmostEqual(area(ring["polygons"]), 4.2**2 - 3.8**2, delta=0.02)
        self.assertEqual(polygon["net"], "A")
        self.assertEqual(area(polygon["polygons"]), 6)
        self.assertEqual(label["kind"], "text")
        self.assertTrue(label["polygons"])
        self.assertIsNone(board_text["footprint"])
        self.assertEqual(board_text["layer"], "B.Cu")
        self.assertTrue(board_text["polygons"])

    def test_text_artwork_preserves_glyph_knockout_and_rotation_invariants(self):
        snap = pcb_snapshot.snapshot(self.fidelity_run("text_artwork"))
        self.assertTrue(snap.result["ok"], snap.result["errors"] or snap.result["warnings"])
        graphics = {g["id"]: g["polygons"] for g in snap.result["data"]["copper_graphics"]}
        for plain_id, knockout_id in ((530, 532), (531, 533)):
            with self.subTest(plain=plain_id):
                plain, knockout = graphics[uid(plain_id)], graphics[uid(knockout_id)]
                self.assertEqual(len(plain), 1)
                self.assertEqual(len(plain[0]["holes"]), 1)
                self.assertEqual(len(knockout), 2)
                self.assertEqual(sum(len(p["holes"]) for p in knockout), 1)
                background = next(p for p in knockout if p["holes"])
                island = next(p for p in knockout if not p["holes"])
                outer_area = area([{"outer": background["outer"], "holes": []}])
                self.assertAlmostEqual(outer_area - area(knockout), area(plain), delta=0.001)
                counter_area = area([{"outer": plain[0]["holes"][0], "holes": []}])
                self.assertAlmostEqual(area([island]), counter_area, delta=0.001)
        for zero, rotated in ((530, 531), (532, 533)):
            self.assertAlmostEqual(area(graphics[uid(zero)]), area(graphics[uid(rotated)]), delta=0.001)
            self.assertEqual(sum(len(p["holes"]) for p in graphics[uid(zero)]),
                             sum(len(p["holes"]) for p in graphics[uid(rotated)]))

    def test_technical_layers_use_file_identifiers_not_display_names(self):
        snap = pcb_snapshot.snapshot(self.fidelity_run("technical_names"))
        self.assertTrue(snap.result["ok"], snap.result["errors"] or snap.result["warnings"])
        data = snap.result["data"]
        self.assertEqual(data["footprints"][0]["reference_text"]["layer"], "F.SilkS")
        self.assertEqual(set(data["footprints"][0]["courtyards"]), {"F.CrtYd", "B.CrtYd"})
        pads = {p["id"]: p for p in data["non_copper_pads"]}
        self.assertEqual(pads[uid(540)]["technical_layers"], ["F.SilkS"])
        self.assertEqual(pads[uid(541)]["technical_layers"], ["B.CrtYd"])

    def test_shared_facts_keeps_legacy_layout_and_values(self):
        facts = board_facts(self.board, self.snap.output_dir / "facts.json")
        self.assertEqual(facts["schema"], FACTS_SCHEMA)
        self.assertRegex(facts["kicad_version"], r"^10\.")
        self.assertEqual(set(facts), {"schema", "board", "kicad_version", "footprints", "tracks", "vias", "zones",
                                     "copper_layers", "copper_ids", "nets", "has_board_outline", "min_clearance",
                                     "min_hole_clearance", "outline_sha1", "land_tolerance", "artwork"})
        self.assertEqual((facts["copper_ids"][0], facts["copper_ids"][-1]), ("F.Cu", "B.Cu"))
        self.assertEqual(len(facts["copper_ids"]), len(facts["copper_layers"]))
        canonical_tracks = {t["id"]: t for t in self.geometry["tracks"]}
        for t in facts["tracks"]:
            for key in ("id", "kind", "net", "layer", "width", "start", "end", "length", "locked"):
                self.assertEqual(t[key], canonical_tracks[t["id"]][key])
        self.assertEqual(len(facts["zones"]), 2)  # the board's own; a footprint's are listed under it
        owned = [z for z in self.geometry["zones"] if z["footprint"] is not None]
        self.assertEqual([(f["id"], z["id"], z["name"]) for f in facts["footprints"] for z in f["zones"]],
                         [(z["footprint"], z["id"], z["name"]) for z in owned])
        areas = {a["id"]: a for a in rule_areas(facts)}
        judged = [z for z in self.geometry["zones"] if z["rule_area"]]
        self.assertEqual([(z["id"], z["name"]) for z in judged], [(uid(120), "antenna")])
        for z in judged:
            a = areas[z["id"]]
            self.assertEqual((a["owner"]["id"], a["name"], a["layers"]), (z["footprint"], z["name"], z["layers"]))
            self.assertEqual({**a["rules"]}, {"no_zone_fills" if k == "copperpour" else f"no_{k}": v
                                              for k, v in z["rules"].items()})
            shapes = [Polygon(a["outline"][0][0]), Polygon(z["outline"][0]["outer"])]
            self.assertAlmostEqual(shapes[0].symmetric_difference(shapes[1]).area, 0, places=6)
            self.assertAlmostEqual(shapes[0].area, 4, places=6)
        self.assertEqual(len(facts["footprints"][0]["pads"]), 4)

    def test_reusable_placement_and_place_command_agree(self):
        spec = self.snap.output_dir / "placement.json"
        spec.write_text(json.dumps({"J1": [10, 20, 90, "B"]}))
        placed = self.snap.output_dir / "placed.kicad_pcb"
        rc, out, err, _ = core.run_cmd([core.KICAD_PY, core.OPS, "place", "--board", self.board,
                                      "--spec", spec, "--out", placed], timeout=30)
        self.assertEqual(rc, 0, err)
        self.assertEqual(core.last_json(out), {"placed": 1, "flipped": ["J1"], "locked_moved": []})
        facts = board_facts(placed, self.snap.output_dir / "placed-facts.json")
        self.assertEqual((facts["footprints"][0]["pos"], facts["footprints"][0]["rot"],
                          facts["footprints"][0]["layer"]), ([10, 20], 90, "B.Cu"))
        code = (
            "import json,pcbnew; from kicad_ops import apply_placements; "
            f"b=pcbnew.LoadBoard({str(self.board)!r}); "
            "print(json.dumps(apply_placements(b, {'missing':[0,0,0,'F'],'J1':[0,0,0,'F']}))); "
            "print(json.dumps([pcbnew.ToMM(f.GetPosition().x) for f in b.GetFootprints()]))"
        )
        rc, out, err, _ = core.run_cmd([core.KICAD_PY, "-c", code], cwd=core.OPS.parent, timeout=30)
        self.assertEqual(rc, 0, err)
        self.assertIn('"unknown_refs": ["missing"]', out)
        self.assertIn("[4.0]", out)


if __name__ == "__main__":
    unittest.main()
