"""Local analysis isolation, coverage semantics and parity on the public two-resistor fixture."""
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from kai import core, lifecycle, pcb_aux, pcb_aux_worker, pcb_io  # noqa: E402
from kai.pcb_contract import validate_result  # noqa: E402
from test_pcb_cli import TempRun, kai_pcb, tree  # noqa: E402


class AnalysisFixture(TempRun):
    def setUp(self):
        example = REPO / "examples/two-resistor/two_resistor.kicad_pcb"
        self.run = self.make_run(example.read_text(encoding="utf-8"))
        self.board = pcb_io.resolve_board(self.run)

    def invoke(self, command, *args, expected=0):
        code, stdout, stderr = kai_pcb(*command.split(), self.run.path, *args)
        self.assertEqual(code, expected, stderr + stdout)
        summary = json.loads(stdout)
        path = Path(summary["result"])
        self.assertTrue(path.is_relative_to(self.run.path / "scratch/pcb"))
        self.assertEqual(core.sha256_file(path), summary["result_sha256"])
        result = validate_result(json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(result["ok"], expected == 0)
        details = result["data"] or result["partial"]
        self.assertTrue(details["diagnostic_only"])
        self.assertEqual(summary["summary"], details["summary"])
        return result, details


class AuxiliaryTest(AnalysisFixture, unittest.TestCase):
    def test_locked_snapshot_does_not_inherit_settings_or_edit_inputs(self):
        self.board.with_suffix(".kicad_dru").write_text("(version 1)")
        (self.board.parent / "project.kct").write_text("ignored")
        before = tree(self.board.parent)

        def simulate(cmd, *, cwd, timeout, env):
            self.assertTrue(lifecycle.holds_lock(self.run.path))
            self.assertEqual(timeout, 13)
            self.assertEqual(cmd[0], core.VENV_PY)
            self.assertIn("-I", cmd)
            self.assertEqual(Path(env["TEMP"]), cwd)
            self.assertEqual(set(tree(cwd)), {"input/board.kicad_pcb", "input/board.kicad_pro", "input/board.kicad_dru"})
            copy = cwd / "input/board.kicad_pcb"
            self.assertFalse(os.path.samefile(copy, self.board))
            self.assertEqual(pcb_io.input_hashes(self.run, copy), pcb_io.input_hashes(self.run, self.board))
            options = json.loads(cmd[-1])
            self.assertEqual(options, {"placement_suggestions": {"component": "U1", "max_suggestions": 3}})
            return 0, json.dumps({"tool": "placement_suggestions", "result": {
                "success": True, "count": 0, "suggestions": []}}), "", 0.01

        with mock.patch.object(core, "run_cmd", simulate):
            result, _ = self.invoke("placement suggest", "--component", "U1", "--limit", 3, "--timeout", 13)
        self.assertEqual(tree(self.board.parent), before)
        self.assertEqual(result["input_hashes"], pcb_io.input_hashes(self.run, self.board))
        self.assertFalse(lifecycle.holds_lock(self.run.path))

    def test_invalid_inputs_refused_before_worker(self):
        with mock.patch.object(core, "run_cmd") as worker:
            for cmd, opts in [
                ("placement analyze", ["--weight", "area=nan"]),
                ("placement analyze", ["--weight", "area=1", "--weight", "area=2"]),
                ("placement analyze", ["--weight", "other=2"]),
                ("placement suggest", ["--limit", "51"]),
                ("inspect", ["--board", "scratch:scratch/../../outside.kicad_pcb"]),
                ("inspect", ["--aspect", "nets", "--layer", "F.Cu"]),
                ("mistakes", ["--timeout", "3601"]),
                ("clearance", ["--item", ""]),
            ]:
                with self.subTest(cmd=cmd, opts=opts):
                    self.assertEqual(kai_pcb(*cmd.split(), self.run.path, *opts)[0], 2)
            os.link(self.board.with_suffix(".kicad_pro"), self.outside / "alias")
            self.assertEqual(kai_pcb("inspect", self.run.path)[0], 2)
            worker.assert_not_called()
        self.assertFalse(list((self.run.path / "scratch/pcb").glob("*")))

    def test_stale_rules_refuse_result(self):
        def changed(*args, **kwargs):
            self.board.with_suffix(".kicad_dru").write_text("(version 1)")
            return 0, "{}", "", 0
        with mock.patch.object(core, "run_cmd", changed):
            code, _, err = kai_pcb("inspect", self.run.path)
        self.assertEqual(code, 2, err)
        self.assertIn("stale input hash", err)
        self.assertEqual(self.outputs(self.run, "inspect"), [])

    def test_failed_or_incomplete_worker_cannot_produce_success(self):
        good = json.dumps({"tool": "list_mistake_categories", "result": {"total_categories": 2, "total_checks": 4}})
        for rc, out, state in [(124, good, "timed_out"), (1, "", "error"), (0, "not JSON", "error"),
                               (0, good, "error"), (0, good + "\n" + good, "error")]:
            with self.subTest(out=out), mock.patch.object(core, "run_cmd", return_value=(rc, out, "error", 1)):
                result, data = self.invoke("mistakes", expected=1)
                self.assertEqual(result["completeness"], state)
                if out.startswith(good):
                    self.assertIn("list_mistake_categories", data["raw"])

    def test_worker_refuses_writes_and_network_interfaces(self):
        for tool in ("route_net_auto", "parts_lookup", "generate_pcb", "screenshot_board"):
            with self.assertRaises(ValueError):
                pcb_aux_worker._compute(tool, "ignored", {})
        for event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system"):
            with self.assertRaises(PermissionError):
                pcb_aux_worker._local_only(event, ())


@unittest.skipUnless(importlib.util.find_spec("kicad_tools"), "requires the optional analysis extra")
class ParityTest(AnalysisFixture, unittest.TestCase):
    def test_categories_without_a_board(self):
        self.board.unlink()
        result, data = self.invoke("mistakes", "--list-categories")
        self.assertIsNone(result["input_hashes"]["board"])
        self.assertEqual(data["raw"], {"list_mistake_categories":
            pcb_aux_worker._compute("list_mistake_categories", "", {})})
        for flag, param in (("--board", "original"), ("--category", "via_placement"), ("--severity", "error")):
            self.assertEqual(kai_pcb("mistakes", self.run.path, "--list-categories", flag, param)[0], 2)

    def test_nine_pinned_diagnostics_match_the_local_provider_on_the_same_copy(self):
        untouched = tree(self.board.parent)
        seen = set()
        for cmd, opts, status in [
            ("placement analyze", ["--skip-thermal", "--weight", "area=0.2"], 1),
            ("placement suggest", ["--limit", "1"], 0),
            ("inspect", [], 0),
            ("inspect", ["--aspect", "footprints", "--reference-prefix", "R"], 0),
            ("inspect", ["--aspect", "layers"], 0),
            ("inspect", ["--aspect", "nets", "--unrouted-only"], 0),
            ("inspect", ["--aspect", "zones", "--net-name", "GND", "--layer", "F.Cu"], 0),
            ("inspect", ["--aspect", "design_rules"], 0),
            ("inspect", ["--aspect", "unrouted"], 0),
            ("mistakes", [], 1),
            ("clearance", ["--item", "R1", "--other", "R2"], 1),
        ]:
            with self.subTest(command=cmd, opts=opts):
                result, data = self.invoke(cmd, *opts, expected=status)
                self.assertFalse(result["errors"])
                params = result["parameters"]["calls"]
                self.assertEqual(set(data["raw"]), set(params))
                seen.update(params)
                for name, options in params.items():
                    args = {k: v for k, v in options.items() if v is not None}
                    old = pcb_aux_worker._compute(name, str(self.board), args)
                    new = data["raw"][name]
                    # The worker always sees a private copy with a fixed basename.
                    for key in ("file_path", "pcb_path", "pcb_file"):
                        if key in old:
                            self.assertTrue(new[key].endswith("board.kicad_pcb"))
                            old[key] = new[key]
                    self.assertEqual(new, json.loads(json.dumps(old)))
                summary = data["summary"]
                if cmd == "placement analyze":
                    self.assertEqual(data["raw"]["placement_analyze"]["categories"]["thermal"], 100)
                    self.assertNotIn("thermal", summary["placement_analyze"]["scores"])
                    self.assertIsNone(summary["placement_analyze"]["overall_score"])
                    self.assertIsNone(summary["evaluate_placement"]["routed_length_mm"])
                if cmd == "mistakes":
                    self.assertIn("BomFieldHealthCheck", summary["detect_mistakes"]["missing"])
                if cmd == "clearance":
                    self.assertTrue(data["raw"]["measure_clearance"]["passes_rules"])
                    self.assertEqual(summary["measure_clearance"]["comparison"], "UNVERIFIABLE")
        self.assertEqual(seen, {"board_summary", "board_inspect", "get_unrouted_nets", "measure_clearance",
                                "detect_mistakes", "list_mistake_categories", "evaluate_placement",
                                "placement_analyze", "placement_suggestions"})
        self.assertEqual(tree(self.board.parent), untouched)

    def test_provider_failure_and_unfiltered_placement(self):
        _, data = self.invoke("placement analyze")
        self.assertIsNotNone(data["summary"]["placement_analyze"]["overall_score"])
        result, data = self.invoke("placement suggest", "--component", "ABSENT", expected=1)
        self.assertFalse(data["raw"]["placement_suggestions"]["success"])
        self.assertIn("ABSENT", result["errors"][0]["reason"])
