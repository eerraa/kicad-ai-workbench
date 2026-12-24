"""Redacted per-run diagnostic history and rendered output on public fixtures."""
import importlib.util
import json
import unittest

from kai import core
from kai.run import Run
from test_lifecycle import Base, kai


class DiagnosticCalls(Base):
    def test_all_local_diagnostics_report_failed_coverage(self):
        from kai import pcb_aux
        for tool in ("board_summary", "board_inspect", "get_unrouted_nets", "measure_clearance",
                     "detect_mistakes", "list_mistake_categories", "evaluate_placement",
                     "placement_analyze", "placement_suggestions"):
            with self.subTest(tool=tool):
                for code, body, state in ((124, "", "timed_out"), (0, "", "error"),
                                          (0, json.dumps({"tool": tool, "result": {"success": False}}), "error")):
                    actual, info, _, errors = pcb_aux._collect({tool: {}}, code, body, "")
                    self.assertEqual(actual, state)
                    self.assertTrue(errors)
                    self.assertEqual(info["summary"][tool]["coverage"], "failed")

    def test_stats_and_eviction(self):
        from kai.diagnostic_calls import History, record
        history = History()
        for i in range(211):
            history.add(record("board_summary" if i % 2 else "board_inspect", i, .1,
                               "handler_reported" if i % 4 == 0 else None))
        rows = history.query(limit=200, status="error")
        self.assertEqual(rows["stats"]["buffer_size"], 200)
        self.assertEqual(rows["stats"]["total_calls"], 211)
        self.assertEqual(len(rows["calls"]), 50)
        self.assertEqual(rows["calls"][-1]["started_at"], 12)
        self.assertEqual(rows["stats"]["total_errors"], 53)
        self.assertEqual(rows["stats"]["calls_by_tool"], {"board_summary": 105, "board_inspect": 106})

    @unittest.skipUnless(importlib.util.find_spec("kicad_tools"), "analysis provider required")
    def test_filters_scope_and_error_classes(self):
        rc, ctx, err = kai("start", core.WORKBENCH / "examples/two-resistor/two_resistor.kicad_pro",
                           "--name", "parity", "--profile", "default")
        self.assertEqual(rc, 0, err)
        run = Run(ctx["run"])
        self.assertEqual(kai("pcb", "inspect", run.path)[0], 0)
        self.assertEqual(kai("pcb", "placement", "suggest", run.path, "--component", "PRIVATE")[0], 1)
        self.assertEqual(kai("pcb", "clearance", run.path, "--item", "R1", "--other", "PRIVATE")[0], 1)
        names = ["measure_clearance", "placement_suggestions", "board_summary"]
        for args, expected in [([], names), (["--call-status", "error"], names[:2]),
                               (["--limit", "1"], names[:1]), (["--tool-name", "board_summary"], names[-1:])]:
            rc, data, err = kai("status", run.path, "--calls", *args)
            self.assertEqual(rc, 0, err)
            self.assertEqual(data["stats"]["total_calls"], 3)
            self.assertEqual(data["stats"]["errors_by_kind"], {"validation": 1, "handler_reported": 1})
            self.assertEqual([row["tool_name"] for row in data["calls"]], expected)
            self.assertNotIn("PRIVATE", str(data))
            for row in data["calls"]:
                self.assertGreater(row["started_at"], 0)
                self.assertGreater(row["duration_ms"], 0)
        self.assertEqual(kai("status", self.new_run(), "--calls")[1]["calls"], [])

    def test_history_refuses_bad_limits_and_redacts_untrusted_messages(self):
        run = Run(self.new_run())
        for args in (["--limit", "5"], ["--calls", "--limit", "201"], ["--calls", "--limit", "-1"]):
            self.assertEqual(kai("status", run.path, *args)[0], 2)
        run.journal("pcb-analysis", calls=[{"tool_name": "board_summary", "duration_ms": 123,
            "status": "error", "error_kind": "timeout", "started_at": 123, "error_message": "PRIVATE"}])
        rc, out, err = kai("status", run.path, "--calls")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out["stats"]["total_errors"], 1)
        self.assertNotIn("PRIVATE", str(out))


@unittest.skipUnless(importlib.util.find_spec("cairosvg") and core.KICAD_CLI.is_file(), "CairoSVG and KiCad required")
class CaptureTest(Base):
    def test_color_layer_presets_and_schematic(self):
        from kai.review_images import LAYER_PRESETS
        rc, ctx, err = kai("start", core.WORKBENCH / "examples/two-resistor/two_resistor.kicad_pro",
                           "--name", "parity", "--profile", "default")
        self.assertEqual(rc, 0, err)
        run = Run(ctx["run"])
        for i, layers in enumerate(("default", "front", "back", "assembly", "copper", "B.Cu,Edge.Cuts", None)):
            flags = ["--max-size-px", "384"]
            if i in (3, 6):
                flags.extend(["--theme", "KiCad Default"])
            if i in (2, 6):
                flags.append("--black-and-white")
            if layers:
                flags.extend(["--board", "work", "--layers", layers])
            rc, out, err = kai("review", "images", run.path, *flags)
            self.assertEqual(rc, 0, (out, err))
            meta = core.read_json(run.path / out["manifest"]["path"])
            self.assertEqual(len(meta["sheets"]), 1)
            image = meta["sheets"][0]["files"]["png"]
            self.assertEqual(core.sha256_file(run.path / image["path"]), image["sha256"])
            self.assertTrue((run.path / image["path"]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(max(image["width_px"], image["height_px"]), 384)
            self.assertEqual(meta["options"]["black_and_white"], i in (2, 6))
            self.assertEqual(meta["options"]["theme"], "KiCad Default" if i in (3, 6) else None)
            if layers:
                self.assertEqual(meta["options"]["requested_layers"], LAYER_PRESETS.get(layers, layers).split(","))
        calls = kai("status", run.path, "--calls")[1]
        self.assertEqual(calls["stats"]["calls_by_tool"], {"screenshot_board": 6, "screenshot_schematic": 1})
