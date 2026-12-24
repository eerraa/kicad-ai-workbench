"""A scratch-only routing trial must prove persisted copper, never adoption."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import board, core, pcb_aux, pcb_experiment, pcb_io  # noqa: E402
from kai.pcb_contract import validate_result  # noqa: E402
from test_acceptance import kboard, kfp, kseg  # noqa: E402
from test_pcb_cli import KICAD, TempRun, kai_pcb, tree  # noqa: E402


class ExperimentTest(TempRun, unittest.TestCase):
    def setUp(self):
        self.run = self.make_run(kboard(kfp(1, "J1", 5, 5, pads=(("1", 0, 0, "A"),)),
                                        kfp(2, "J2", 15, 5, pads=(("1", 0, 0, "A"),))))
        self.pcb = pcb_io.resolve_board(self.run)
        self.pcb.with_suffix(".kicad_sch").write_text('(kicad_sch (version 20240108) (generator "kai"))')
        self.critical = self.run.path / "critical-nets.json"
        self.critical.write_text('{"nets":{"B":{}}}')
        self.before = tree(self.run.tree("work"))

    def invoke(self, expected=1):
        code, out, err = kai_pcb("route-experiment", self.run.path, "--net", "A")
        self.assertEqual(code, expected, err + out)
        self.assertEqual(tree(self.run.tree("work")), self.before)
        self.assertFalse((self.run.path / "candidates").exists())
        self.assertFalse((self.run.path / "scratch/edit").exists())
        summary = json.loads(out)
        result_path = Path(summary["result"])
        self.assertEqual(core.sha256_file(result_path), summary["result_sha256"])
        result = validate_result(json.loads(result_path.read_text(encoding="utf-8")))
        self.assertEqual(summary["summary"]["evidence_complete"], expected == 0)
        self.assertFalse(summary["summary"]["adoptable"])
        return result, result_path.parent

    def test_critical_and_unreviewed_nets_refused_before_execution(self):
        for value in ('{"nets": {"A":{}}}', '{"nets": {}, "status":"PROPOSED ..."}', 'bad', '{}'):
            with self.subTest(value=value), mock.patch.object(core, "run_cmd") as worker:
                self.critical.write_text(value)
                self.assertEqual(kai_pcb("route-experiment", self.run.path, "--net", "A")[0], 2)
                worker.assert_not_called()

    def test_timeout_offboard_or_missing_output_never_claim_completion(self):
        valid = {"footprints": [{"pads": [{"net": "A", "inside_outline": True}] * 2}]}
        for scenario in ("offboard", "timeout", "missing", "invalid"):
            facts = valid if scenario != "offboard" else {"footprints": []}
            raw = {"tool": "route_net_auto", "result": {
                "net_name": "A", "success": True, "partial": False, "warnings": [], "output_path": "not-saved"}}
            output = "not JSON" if scenario == "invalid" else json.dumps(raw)
            rc = 124 if scenario == "timeout" else 0
            with self.subTest(scenario=scenario), mock.patch.object(board, "board_facts", return_value=facts), \
                    mock.patch.object(pcb_aux, "launch", return_value=(rc, output, "")) as worker:
                result, _ = self.invoke()
                self.assertEqual(worker.called, scenario != "offboard")
                self.assertEqual(result["completeness"], "timed_out" if rc else "incomplete")
                self.assertTrue(result["errors"])

    def test_warnings_partial_or_incomplete_persistence_are_blockers(self):
        result = {"net_name": "A", "success": True, "partial": False, "warnings": [], "output_path": str(self.pcb),
                  "segments_written": 1, "segments_deduplicated": 0, "segment_count": 1,
                  "vias_written": 0, "vias_deduplicated": 0, "via_count": 0}
        pcb_experiment._check_saved(result, self.pcb, "A", "")
        for change in ({"warnings": ["save failed"]}, {"partial": True}, {"net_name": "B"},
                       {"segments_written": 0}, {"violations": ["clearance"]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                pcb_experiment._check_saved(dict(result, **change), self.pcb, "A", "")
        with self.assertRaises(ValueError):
            pcb_experiment._check_saved(result, self.pcb, "A", "Failed to persist via")

    def test_existing_changes_and_foreign_copper_refused(self):
        output = self.run.path / "scratch/changed.kicad_pcb"
        trial = self.pcb.read_text().rstrip()[:-1] + kseg(30, "A", 5, 5, 15, 5) + ")"
        output.write_text(trial.replace('"J1"', '"J9"'))
        with self.assertRaisesRegex(ValueError, "out-of-scope"):
            pcb_experiment._added_only(self.pcb, output, "A", {"segments_written": 1, "vias_written": 0})
        old = {"pads": [{"id": x, "net": "A"} for x in ("1", "2")], "tracks": [], "vias": []}
        new = dict(old, tracks=[{"id": "3", "net": "B"}])
        with self.assertRaisesRegex(ValueError, "outside requested net"):
            pcb_experiment._check_connectivity(old, new, "A", {"segment": ["3"], "via": []}, None)

    @unittest.skipUnless(KICAD and importlib.util.find_spec("kicad_tools"), "requires KiCad and optional analysis")
    def test_live_two_pad_synthetic_trial_and_reloads_in_kicad(self):
        result, folder = self.invoke(expected=0)
        data = result["data"]
        self.assertEqual(data["summary"]["pad_components"], {"before": 2, "after": 1})
        self.assertEqual(data["summary"]["drc_before"]["unconnected_count"], 1)
        self.assertEqual(data["summary"]["drc_after"]["unconnected_count"], 0)
        self.assertFalse(data["drc_diff"]["data"]["added"])
        self.assertNotEqual(data["output_sha256"], core.sha256_file(self.pcb))
        self.assertTrue(data["raw"]["success"])
        self.assertFalse(data["raw"]["partial"])
        self.assertEqual(data["output_sha256"], core.sha256_file(folder / "trial/board.kicad_pcb"))
