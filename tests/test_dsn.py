"""Unit tests for the DSN/SES round trip (no KiCad needed): kailib.dsn tokenize/parse/dump and net exclusion,
the Freerouting options and record of kailib.routing, arc-net protection in route/inefficiency, and the
local crit_route.py router (skipped where profiles/local is absent)."""
import argparse
import importlib.util
import io
import json
import math
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import core, dsn, routing  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.run import Run  # noqa: E402

DSN = """(pcb test.dsn
  (unit um)
  (parser
    (string_quote ")
    (space_in_quoted_tokens on)
    (host_cad "KiCad's Pcbnew")
  )
  (structure
    (layer F.Cu (type signal))
  )
  (library
    (image R_0402
      (outline (path signal 0.05 -1 0 1 0))
      (pin Rect[T]Pad_0.5x0.5_um 1 -0.5 0)
      (outline (path signal 0.05 -1 1 1 1))
    )
  )
  (placement)
  (network
    (net GND (pins R1-1 R2-1))
    (net "/SIG A" (pins R1-2))
    (net VCC (pins R2-2))
    (class kicad_default GND "/SIG A" VCC
      (circuit (use_via Via[0-1]_600:300_um))
      (rule (width 200) (clearance 200))
    )
  )
)
"""


def section(tree, name):
    return next(c for c in tree if isinstance(c, list) and c and c[0] == name)


class DsnParseTest(unittest.TestCase):
    def test_tokens_quotes_and_string_quote(self):
        toks = list(dsn._dsn_tokens('(parser (string_quote ")(host_cad "KiCad\'s Pcbnew"))(net "/SIG A")'))
        self.assertEqual(toks, ["(", "parser", "(", "string_quote", '"', ")", "(", "host_cad", '"KiCad\'s Pcbnew"',
                                ")", ")", "(", "net", '"/SIG A"', ")"])

    def test_parse_dump_round_trip(self):
        tree = dsn._dsn_parse(DSN)
        self.assertEqual(tree[:2], ["pcb", "test.dsn"])
        self.assertEqual(section(tree, "parser")[1], ["string_quote", '"'])
        text = dsn._dsn_dump(tree)
        self.assertEqual(dsn._dsn_parse(text), tree)
        self.assertEqual(dsn._dsn_dump(dsn._dsn_parse(text)), text)

    def test_dump_layout(self):
        self.assertEqual(dsn._dsn_dump(["a", "b"]), "(a b)")
        self.assertEqual(dsn._dsn_dump(["a", ["b", "c"]]), "(a\n  (b c)\n)")

    def test_unquote(self):
        self.assertEqual([dsn._unquote(t) for t in ('"/SIG A"', "GND", '"', '""')], ["/SIG A", "GND", '"', ""])


class DsnEditTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = Path(t.name, "b.dsn")
        self.path.write_text(DSN, encoding="utf-8")

    def tree(self):
        return dsn._dsn_parse(self.path.read_text(encoding="utf-8"))

    def nets(self):
        return [dsn._unquote(c[1]) for c in section(self.tree(), "network") if isinstance(c, list) and c[0] == "net"]

    def classes(self):
        return {c[1]: c[2:] for c in section(self.tree(), "network") if isinstance(c, list) and c[0] == "class"}

    def test_strip_outlines_keeps_pins(self):
        self.assertEqual(dsn.dsn_strip_outlines(self.path), 2)
        image = section(section(self.tree(), "library"), "image")
        self.assertEqual([c[0] for c in image if isinstance(c, list)], ["pin"])
        self.assertEqual(self.nets(), ["GND", "/SIG A", "VCC"])

    def test_exclude(self):
        res = dsn.dsn_exclude_nets(self.path, exclude={"VCC", "NOT_IN_DSN"})
        self.assertEqual((res["removed_from_network"], res["removed_sample"], res["classes"], res["dsn_nets"]),
                         (1, ["VCC"], {}, 3))
        self.assertEqual(self.nets(), ["GND", "/SIG A"])
        members = [m for m in self.classes()["kicad_default"] if not isinstance(m, list)]
        self.assertEqual(members, ["GND", '"/SIG A"'])

    def test_only(self):
        res = dsn.dsn_exclude_nets(self.path, only={"GND"})
        self.assertEqual(res["removed_sample"], ["/SIG A", "VCC"])
        self.assertEqual(self.nets(), ["GND"])
        rules = [m[0] for m in self.classes()["kicad_default"] if isinstance(m, list)]
        self.assertEqual(rules, ["circuit", "rule"])

    def test_snap_angle_first_in_structure_and_replaced(self):
        self.assertEqual(dsn.dsn_set_snap_angle(self.path, 45), "fortyfive_degree")
        self.assertEqual(dsn.dsn_set_snap_angle(self.path, 90), "ninety_degree")
        structure = section(self.tree(), "structure")
        self.assertEqual(structure[1], ["snap_angle", "ninety_degree"])
        self.assertEqual([c[0] for c in structure[1:]], ["snap_angle", "layer"])  # one, replaced
        self.assertEqual(self.nets(), ["GND", "/SIG A", "VCC"])

    def test_keep_as_class(self):
        res = dsn.dsn_exclude_nets(self.path, exclude={"GND", "VCC"}, keep_as_class={"GND", "/SIG A"})
        self.assertEqual(res["removed_sample"], ["VCC"])
        self.assertEqual(res["classes"], {"KAI_EXCLUDE_kicad_default": ["GND"]})
        self.assertEqual(res["ignored_class_nets"], ["GND"])
        self.assertEqual(self.nets(), ["GND", "/SIG A"])  # kept as connected copper
        cls = self.classes()
        self.assertEqual([m for m in cls["kicad_default"] if not isinstance(m, list)], ['"/SIG A"'])
        moved = cls["KAI_EXCLUDE_kicad_default"]
        self.assertEqual(moved[0], "GND")
        self.assertEqual(moved[1:], [m for m in cls["kicad_default"] if isinstance(m, list)])  # rules copied

    def test_hole_clearances_survive_export_without_changing_pads(self):
        self.path.write_text(DSN.replace(
            "(placement)", '(placement (component R_0402 (place R1 1000 -2000 front 0)))')
            .replace("1 -0.5 0", "1 -500 0")
            .replace("(layer F.Cu (type signal))", "(layer F.Cu (type signal))\n    (layer B.Cu (type signal))"),
            encoding="utf-8")
        before = section(self.tree(), "library")
        # Exercise the actual KiCad extraction as well as DSN writing. Only the
        # pcbnew boundary is fake; its dimensions match a 0.7 mm local-clearance hole.
        api = mock.MagicMock()
        api.ToMM.side_effect = lambda n: n / 1_000_000
        api.PAD_ATTRIB_NPTH = 3
        spec = importlib.util.spec_from_file_location("hole_ops", core.OPS)
        ops = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"pcbnew": api}):
            spec.loader.exec_module(ops)
        board, fp, pad = mock.Mock(), mock.Mock(), mock.Mock()
        board.GetEnabledLayers.return_value.CuStack.return_value = [0, 31]
        board.GetLayerName.side_effect = {0: "F.Cu", 31: "B.Cu"}.__getitem__
        settings = board.GetDesignSettings.return_value
        settings.m_HoleClearance = 200000
        settings.m_NetSettings.GetEffectiveNetClass.return_value.GetClearance.return_value = 150000
        board.GetFootprints.return_value = [fp]
        fp.Pads.return_value = [pad]
        fp.GetReference.return_value = "R1"
        fp.IsFlipped.return_value = False
        fp.GetLocalClearance.return_value = 900000
        pad.HasHole.return_value = True
        pad.GetAttribute.return_value = 3
        pad.GetLocalClearance.return_value = 700000
        pad.GetDrillSize.return_value = mock.Mock(x=3987800, y=3987800)
        pad.GetPosition.return_value = mock.Mock(x=10000000, y=20000000)
        pad.m_Uuid.AsString.return_value = "round"
        holes = ops._routing_holes(board)
        self.assertEqual(holes["keepouts"][0]["clearance"], 0.7)
        holes["keepouts"].append(
            {"id": "slot", "layers": ["F.Cu"],
             "shape": ["polygon", "0", "0", "0", "1", "0", "1", "3", "0", "3"]})
        holes["pins"] = [{"ref": "R1", "pos": [-0.5, 0], "clearance": 0.7}]
        result = dsn.dsn_hole_clearances(self.path, holes)
        structure = section(self.tree(), "structure")
        keepouts = [c for c in structure if isinstance(c, list) and c[0] == "keepout"]
        self.assertEqual(keepouts[0][2], ["circle", "F.Cu", "5387.8", "10000", "-20000"])
        self.assertEqual(keepouts[1][2], ["circle", "B.Cu", "5387.8", "10000", "-20000"])
        self.assertEqual(section(keepouts[0], "clearance_class"), ["clearance_class", "null"])
        self.assertEqual(keepouts[2][2], ["polygon", "F.Cu", "0", "0", "0", "1000", "0",
                                         "1000", "3000", "0", "3000"])
        self.assertEqual(section(self.tree(), "library"), before)
        place = section(section(section(self.tree(), "placement"), "component"), "place")
        self.assertEqual(section(place, "pin")[1], "1")
        self.assertEqual((result["keepouts"], result["pins"]), (3, 1))
        for pad, fp, net, want in ((0.7, 0.9, 0.15, 0.7), (None, 0.6, 0.15, 0.6),
                                   (None, None, 0.3, 0.3), (0.1, 0.8, 0.3, 0.2),
                                   (None, None, 0.15, 0.2)):
            self.assertEqual(dsn.hole_clearance(pad, fp, net, 0.2), want)

    def test_hole_clearance_finds_rotated_plated_pins(self):
        # KiCad writes a pad rotated within its footprint as (pin <padstack> (rotate <deg>) <id> <x> <y>).
        self.path.write_text(DSN.replace(
            "(placement)", '(placement (component R_0402 (place R1 1000 -2000 front 0)))')
            .replace("Rect[T]Pad_0.5x0.5_um 1 -0.5 0", "Oval[A]Pad_1.7x1.7_um (rotate 90) 1 -500 0"),
            encoding="utf-8")
        holes = {"minimum": 0.2, "keepouts": [], "pins": [{"ref": "R1", "pos": [-0.5, 0], "clearance": 0.7}]}
        self.assertEqual(dsn.dsn_hole_clearances(self.path, holes)["pins"], 1)
        place = section(section(section(self.tree(), "placement"), "component"), "place")
        self.assertEqual(section(place, "pin"), ["pin", "1", ["clearance_class", "kaiholepin0"]])

    def test_hole_keepouts_name_the_layer_as_the_dsn_declares_it(self):
        # A renamed copper layer is exported verbatim; an escaped name would be a layer Freerouting never saw.
        self.path.write_text(DSN.replace("(layer F.Cu (type signal))", "(layer 전면 (type signal))"),
                             encoding="utf-8")
        keepout = {"layers": ["전면"], "shape": ["circle", "1", "0", "0"]}
        dsn.dsn_hole_clearances(self.path, {"minimum": 0.2, "pins": [], "keepouts": [keepout]})
        self.assertEqual(section(section(self.tree(), "structure"), "keepout")[2], ["circle", "전면", "1000", "0", "0"])
        with self.assertRaisesRegex(ValueError, "not in the DSN: B.Cu"):
            dsn.dsn_hole_clearances(self.path, {"minimum": 0.2, "pins": [],
                                                "keepouts": [dict(keepout, layers=["B.Cu"])]})


class Captured(io.TextIOWrapper):
    """A stdout stand-in that, like the real one, has reconfigure() (core.print_json calls it)."""

    def __init__(self):
        super().__init__(io.BytesIO(), encoding="utf-8")

    def getvalue(self) -> str:
        self.flush()
        return self.buffer.getvalue().decode("utf-8")


def temp_run(case, files) -> Path:
    """A run folder in a temp runs/ (RUNS patched: Run admits only its direct children)."""
    t = tempfile.TemporaryDirectory()
    case.addCleanup(t.cleanup)
    p = mock.patch.object(runmod, "RUNS", Path(t.name))
    p.start()
    case.addCleanup(p.stop)
    case.addCleanup(core.set_active_run, None)
    run = Path(t.name) / "20260101-000000-route"
    for rel, text in files.items():
        (run / rel).parent.mkdir(parents=True, exist_ok=True)
        (run / rel).write_text(text, encoding="utf-8")
    (run / "reports").mkdir(parents=True, exist_ok=True)
    (run / "run.json").write_text(json.dumps({"project_rel_dir": "proj", "project_name": "p", "copied_dirs": ["proj"],
                                              "accepted": []}))
    return run


IMPORTED = {"restored_lock_flags": 3, "stripped_new_items_on_forbidden_nets": 0, "stripped_nets": [],
            "footprints_restored": 88, "footprint_max_shift_mm": 2.6e-05, "footprint_max_rotation_deg": 0.0,
            "footprints_flipped_back": [], "footprints_not_restored": [], "footprints_unknown": []}


class FreeroutingRoundTripTest(unittest.TestCase):
    """_route_freerouting / make_candidate with the KiCad and Java steps replaced by a fake run_cmd."""

    def setUp(self):
        pro = {"board": {"design_settings": {"rules": {"min_copper_edge_clearance": 0.15}}}}
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "board", "work/proj/p.kicad_pro": json.dumps(pro)})
        self.calls, self.result = [], {"routed": 70, "unrouted": 1, "status": "COMPLETED"}
        self.router_rc, self.session = 0, True
        self.import_out = json.dumps(IMPORTED)
        p = mock.patch.object(routing, "run_cmd", self.fake_run_cmd)
        p.start()
        self.addCleanup(p.stop)

    def fake_run_cmd(self, cmd, **kw):
        s = [str(c) for c in cmd]
        self.calls.append((s, kw))
        if "prepare" in s:
            Path(s[s.index("--dsn") + 1]).write_text(DSN, encoding="utf-8")
            Path(s[s.index("--locks") + 1]).write_text(json.dumps(
                {"holes": {"minimum": 0.2, "keepouts": [], "pins": []}}))
            return 0, "{}", "", 0.1
        if "-de" in s:
            if self.session:
                Path(s[s.index("-do") + 1]).write_text("(session b.ses)")
            res = next(x.split("=", 1)[1] for x in s if x.startswith("--router.result_json="))
            if self.result is not None:
                Path(res).write_text(self.result if isinstance(self.result, str) else json.dumps(self.result))
            return self.router_rc, "", "", 12.0
        return 0, self.import_out, "", 0.5  # import-ses

    def route(self, timeout, angle=None, fanout=None, source=None):
        work = self.run_dir / "candidates/001-freerouting-t/_route"
        work.mkdir(parents=True)
        (work / "base-facts.json").write_text(json.dumps({"zones": [], "nets": ["A"]}))
        res = routing._route_freerouting(Run(self.run_dir), source or self.run_dir / "work/proj/p.kicad_pcb",
                                         work / "out.kicad_pcb", work, set(), set(),
                                         argparse.Namespace(passes=100, threads=0, timeout=timeout, angle=angle),
                                         fanout)
        fr, kw = next((s, kw) for s, kw in self.calls if "-de" in s)
        return res, fr, kw, work

    def set_profile(self, profile):
        meta = json.loads((self.run_dir / "run.json").read_text())
        (self.run_dir / "run.json").write_text(json.dumps(dict(meta, profile=profile)))

    def test_edge_clearance_comes_from_the_selected_adjacent_project(self):
        from kai import edit
        selected = edit.edit_prepare(Run(self.run_dir), "placed")
        selected["pro"].write_text(json.dumps(
            {"board": {"design_settings": {"rules": {"min_copper_edge_clearance": 0.4}}}}))
        _, command, _, _ = self.route(600, source=selected["pcb"])
        self.assertIn("--router.copper_to_edge_clearance_um=400", command)
        self.assertNotIn("--router.copper_to_edge_clearance_um=150", command)

    def test_snap_angle_from_option_profile_or_none(self):
        res, fr, _, work = self.route(600)
        self.assertNotIn("snap_angle", (work / "board.dsn").read_text())  # as before styles: Freerouting's 45
        self.assertEqual((res["snap_angle"], res["snap_angle_from"], res["fanout"]), (None, None, None))
        self.assertFalse([x for x in fr if "fanout" in x])
        for profile, angle, want in (({}, 90, (90, "--angle")), ({"style": {"angle": 90}}, None, (90, "profile style")),
                                     ({"style": {"angle": 90}}, 45, (45, "--angle"))):
            with self.subTest(profile=profile, angle=angle):
                self.calls.clear()
                shutil.rmtree(self.run_dir / "candidates")
                self.set_profile(profile)
                res, fr, _, work = self.route(600, angle=angle, fanout=False)
                self.assertEqual((res["snap_angle"], res["snap_angle_from"]), want)
                token = dsn.SNAP_ANGLES[want[0]]
                self.assertIn(f"(snap_angle {token})", (work / "board.dsn").read_text())
                self.assertIn("--router.fanout.enabled=false", fr)

    def test_import_result_read_through_swig_noise(self):
        leak = "swig/python detected a memory leak of type 'PCB_TRACK *', no destructor found."
        imported = dict(IMPORTED, stripped_new_items_on_forbidden_nets=4, stripped_nets=["GND"])
        self.import_out = (f"{leak}\n{leak[:62]}{json.dumps(imported)}{leak[:20]}\n{leak[62:]}\n{leak}\n")
        res = self.route(600)[0]
        self.assertEqual((res["stray_copper_removed"], res["stray_copper_nets"]), (4, ["GND"]))
        self.assertEqual((res["footprints_restored"], res["footprint_max_shift_mm"]), (88, 2.6e-05))

    def test_job_timeout_ends_before_kais_timeout_and_the_result_is_kept(self):
        res, fr, kw, work = self.route(1800)
        self.assertIn("--router.job_timeout=00:29:00", fr)
        self.assertIn(f"--router.result_json={work / 'freerouting-result.json'}", fr)
        self.assertEqual(kw["timeout"], 1800)  # kai still kills the process at its own limit
        self.assertEqual((res["ok"], res["job_timeout"], res["router_result"]), (True, "00:29:00", self.result))
        self.assertEqual((res["footprints_restored"], res["footprint_max_shift_mm"]), (88, 2.6e-05))

    def test_short_timeouts(self):
        self.assertEqual(self.route(600)[0]["job_timeout"], "00:09:00")
        self.calls.clear()
        (self.run_dir / "candidates").rename(self.run_dir / "candidates-600")
        self.assertEqual(self.route(90)[0]["job_timeout"], "00:00:45")

    def test_timeout_retains_importable_session_but_missing_session_fails(self):
        self.result = {"final_state": "TIMED_OUT", "output_written": True}
        res = self.route(90)[0]
        self.assertTrue(res["ok"])
        self.assertEqual(res["router_result"]["final_state"], "TIMED_OUT")
        self.assertTrue(any("import-ses" in cmd for cmd, _ in self.calls))
        self.calls.clear()
        (self.run_dir / "candidates").rename(self.run_dir / "candidates-partial")
        self.router_rc, self.session, self.result = 124, False, None
        res = self.route(90)[0]
        self.assertFalse(res["ok"])
        self.assertEqual(res["router_rc"], 124)
        self.assertFalse(any("import-ses" in cmd for cmd, _ in self.calls))

    def test_missing_or_cut_short_result(self):
        self.result = None
        self.assertIsNone(self.route(600)[0]["router_result"])
        self.calls.clear()
        (self.run_dir / "candidates").rename(self.run_dir / "candidates-none")
        self.result = '{"routed": 7'
        self.assertIn("unreadable", self.route(600)[0]["router_result"])

    def test_candidate_record_carries_the_router_result(self):
        stubs = {"board_facts": lambda pcb, out: {"nets": ["A"], "zones": []}, "critical_set": lambda run: set(),
                 "evaluate_candidate": lambda *a: {"integrity": {"ok": True, "issues": []}}}
        with mock.patch.multiple(routing, **stubs):
            rec = routing.make_candidate(Run(self.run_dir), "freerouting", "t", set(), set(),
                                         argparse.Namespace(passes=100, threads=0, timeout=600, angle=None),
                                         notes={"arc_nets_excluded": ["A"]})
        stored = json.loads((self.run_dir / "candidates" / rec["id"] / "candidate.json").read_text())
        self.assertEqual(stored["route"]["router_result"], self.result)
        self.assertEqual(stored["arc_nets_excluded"], ["A"])


def tr(net, start, end, kind="segment", mid=None, length=1.0):
    t = {"id": f"{net}-{start}", "kind": kind, "net": net, "layer": "F.Cu", "start": list(start), "end": list(end),
         "width": 0.2, "length": length}
    return dict(t, mid=list(mid)) if mid else t


ARC_FACTS = {
    "footprints": [{"ref": "R1", "pads": [{"number": "1", "net": "A", "pos": [0, 0], "inside_outline": True},
                                          {"number": "2", "net": "B", "pos": [0, 5], "inside_outline": True}]},
                   {"ref": "R2", "pads": [{"number": "1", "net": "A", "pos": [1, 0], "inside_outline": True},
                                          {"number": "2", "net": "B", "pos": [1, 5], "inside_outline": True}]}],
    "tracks": [tr("A", (0, 0), (1, 0), "arc", (0.5, 2), length=5.0), tr("B", (0, 5), (1, 5), length=5.0),
               tr("USB_DP", (0, 9), (1, 9), "arc", (0.5, 9.5))],
    "vias": [], "zones": [], "nets": ["A", "B", "USB_DP"]}


class ArcNetProtectionTest(unittest.TestCase):
    """KiCad's DSN export turns arcs into chords: nets with arcs are routed only when named."""

    def setUp(self):
        self.run_dir = temp_run(self, {"work/proj/p.kicad_pcb": "board", "work/proj/p.kicad_pro": "{}",
                                       "critical-nets.json": json.dumps({"nets": {"USB_DP": {}}})})
        self.made = []
        stubs = {"board_facts": lambda pcb, out: json.loads(json.dumps(ARC_FACTS)),
                 "make_candidate": lambda run, engine, label, ripup, exclude, a, src_pcb=None, notes=None:
                 self.made.append((ripup, exclude, notes)) or {"route": {"ok": True}}}
        p = mock.patch.multiple(routing, **stubs)
        p.start()
        self.addCleanup(p.stop)

    def route(self, nets=None):
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", Captured()), mock.patch.object(sys, "stderr", err):
            routing.cmd_route(argparse.Namespace(run=str(self.run_dir), nets=nets, exclude=None, allow_critical=False,
                                                 allow_offboard=False, engine="freerouting", label="t", passes=1,
                                                 threads=0, timeout=60, angle=None, no_fanout=False))
        return self.made[-1], err.getvalue()

    def test_automatic_targets_leave_arc_nets_out_and_say_so(self):
        (ripup, exclude, notes), err = self.route()
        self.assertEqual(ripup, set())
        self.assertEqual(exclude, {"A", "USB_DP"})  # USB_DP is excluded as a critical net already
        self.assertEqual(notes, {"arc_nets_excluded": ["A"]})
        self.assertIn("excluding 1 net(s) with arcs", err)

    def test_a_named_arc_net_is_routed_with_a_warning(self):
        (ripup, exclude, notes), err = self.route("A,B")
        self.assertEqual((ripup, exclude, notes), ({"A", "B"}, set(), {"arc_nets_replaced": ["A"]}))
        self.assertIn("their arcs will be replaced", err)

    def test_inefficiency_does_not_propose_arc_nets(self):
        core.write_text(self.run_dir / "reports/baseline-work/facts-work.json", json.dumps(dict(ARC_FACTS, schema=routing.FACTS_SCHEMA)))
        out = Captured()
        with mock.patch.object(routing, "baseline_record", lambda run: {}), mock.patch.object(sys, "stdout", out):
            routing.cmd_inefficiency(argparse.Namespace(run=str(self.run_dir), candidate=None, detour=1.6,
                                                        vias_per_connection=1.0, segments_per_10mm=6.0, top=20))
        res = json.loads(out.getvalue())
        self.assertEqual([r["net"] for r in res["candidates"]], ["B"])
        self.assertEqual(res["arc_nets_skipped"], ["A"])
        self.assertEqual([r["net"] for r in res["arc_nets_flagged"]], ["A"])  # judged, listed apart


if __name__ == "__main__":
    unittest.main()
