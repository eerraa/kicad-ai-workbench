"""Result lines of kicad_ops.py / fillet_ops.py read back through KiCad's SWIG noise (core.last_json).

KiCad's SWIG layer printf()s "swig/python detected a memory leak of type 'PCB_TRACK *', no destructor found." to
the same stdout whenever a removed item's wrapper is freed; block-buffered, it runs into the result line on either
side. Each site that reads a result line is driven with that noise around the line (run_cmd faked)."""
import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, edit, fillet, report, routing  # noqa: E402
from kai import run as runmod  # noqa: E402

LEAK = "swig/python detected a memory leak of type 'PCB_TRACK *', no destructor found."


def noisy(result: dict) -> str:
    """Lead's reproduction (`kicad_ops.py strip` on the ecc83 demo): the leak message cut by the result line,
    its tail on the next line, more leaks before and after, and one running on after the result."""
    return (f"{LEAK}\n{LEAK[:62]}{json.dumps(result)}{LEAK[:20]}\n{LEAK[62:]}\n{LEAK}\n"
            "swig/python detected a memory leak of type 'PCB_VIA *', no destructor found.\n")


class Capture(io.StringIO):
    def reconfigure(self, **_kw):  # core.print_json reconfigures sys.stdout
        pass


class LastJsonTest(unittest.TestCase):
    def test_noise_around_the_result_line(self):
        out = ("swig/python detected a memory leak of type 'PCB_TRACK *', no destru"
               '{"removed_items": 59, "out": "C:/x/stripped.kicad_pcb"}\nctor found.\n')
        self.assertEqual(core.last_json(out), {"removed_items": 59, "out": "C:/x/stripped.kicad_pcb"})
        self.assertEqual(core.last_json(noisy({"a": [1, {"b": 2}]})), {"a": [1, {"b": 2}]})
        self.assertEqual(core.last_json("\n" + json.dumps({"x": 1}) + "\n"), {"x": 1})  # kicad_ops' own emit()

    def test_the_last_result_wins_and_nothing_gives_the_default(self):
        self.assertEqual(core.last_json('{"first": 1}\nnoise\n{"second": 2}noise\n'), {"second": 2})
        self.assertEqual(core.last_json('{"cut": \n{"whole": 1}\n{"cut": 2'), {"whole": 1})
        self.assertEqual(core.last_json(f"{LEAK}\n[1, 2]\n", {}), {})  # a list is no result object
        self.assertIsNone(core.last_json(""))
        self.assertIsNone(core.last_json(None))


class SiteTest(unittest.TestCase):
    """Each command that reads a kicad_ops / fillet_ops result line, with the result wrapped in SWIG noise."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        p = mock.patch.object(runmod, "RUNS", Path(t.name))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)
        self.run_dir = Path(t.name) / "20260101-000000-noise"
        for rel in ("work/proj/p.kicad_pcb", "work/proj/p.kicad_pro"):
            (self.run_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.run_dir / rel).write_text("{}" if rel.endswith(".kicad_pro") else "(kicad_pcb)")
        (self.run_dir / "reports").mkdir()
        (self.run_dir / "run.json").write_text(json.dumps(
            {"project_rel_dir": "proj", "project_name": "p", "copied_dirs": ["proj"], "accepted": []}))
        self.calls = []

    def fake(self, result: dict):
        def run_cmd(cmd, **kw):
            self.calls.append([str(c) for c in cmd])
            return 0, noisy(result), "", 0.1
        return run_cmd

    def call(self, fn, **ns):
        with redirect_stdout(Capture()):
            self.assertEqual(fn(argparse.Namespace(run=str(self.run_dir), **ns)), 0)

    def meta(self) -> dict:
        return json.loads((self.run_dir / "run.json").read_text(encoding="utf-8"))

    def test_bench_prep_strip(self):
        stripped = {"removed_items": 59, "out": "stripped.kicad_pcb"}

        def run_cmd(cmd, **kw):
            s = [str(c) for c in cmd]
            Path(s[s.index("--out") + 1]).write_text("(kicad_pcb stripped)")
            return 0, noisy(stripped), "", 0.1
        with mock.patch.object(report, "run_cmd", run_cmd):
            self.call(report.cmd_bench_prep, i_understand_this_is_a_benchmark=True)
        self.assertEqual(self.meta()["benchmark"]["stripped"], stripped)

    def test_refine_remove_items(self):
        cid = "001-freerouting-t"
        cdir = self.run_dir / "candidates" / cid
        (cdir / "project" / "proj").mkdir(parents=True)
        (cdir / "project" / "proj" / "p.kicad_pcb").write_text("(kicad_pcb)")
        (cdir / "_route").mkdir()
        (cdir / "_route" / "base-facts.json").write_text(json.dumps({"tracks": [], "vias": [], "nets": ["A"]}))
        (cdir / "candidate.json").write_text(json.dumps({"id": cid, "engine": "freerouting", "source_pcb": "x",
                                                         "ripup_nets": [], "excluded_nets": []}))
        drcs = []

        def run_drc(pcb, out_dir, label):  # one router stub on the first pass, none after its removal
            v = [] if drcs else [{"severity": "error", "type": "track_dangling", "items": [{"uuid": "X"}]}]
            drcs.append(label)
            (Path(out_dir) / f"drc-{label}.raw.json").write_text(json.dumps({"violations": v}))
        stubs = {"run_cmd": self.fake({"removed": 1, "nets": ["A"]}), "run_drc": run_drc,
                 "critical_set": lambda run: set(),
                 "evaluate_candidate": lambda *a: {"integrity": {"ok": True, "issues": []}}}
        with mock.patch.multiple(routing, **stubs):
            self.call(routing.cmd_refine, candidate=cid, max_iter=3)
        new = next(d for d in (self.run_dir / "candidates").iterdir() if d.name != cid)
        route = json.loads((new / "candidate.json").read_text(encoding="utf-8"))["route"]
        self.assertEqual(route["refine_passes"], [{"removed": 1, "nets": ["A"]}])
        self.assertEqual(route["removed_items"], 1)
        self.assertEqual(drcs, ["refine0", "refine1"])  # the parsed removal let refine go on to a second pass

    @staticmethod
    def prepared_copy():
        def edit_prepare(run, lbl, force=False):
            root = edit._edit_root(run, lbl)
            (root / "proj").mkdir(parents=True)
            (root / "proj" / "p.kicad_pcb").write_text("(kicad_pcb)")
            return {"pcb": root / "proj" / "p.kicad_pcb"}
        return edit_prepare

    def edit_report(self, label: str) -> dict:
        return json.loads((self.run_dir / "reports" / f"edit-{label}.json").read_text(encoding="utf-8"))

    def test_place(self):
        spec = self.run_dir / "scratch" / "spec.json"
        spec.parent.mkdir()
        spec.write_text(json.dumps({"R1": [1, 2, 90, "F"]}))
        placed = {"placed": 1, "flipped": [], "locked_moved": []}
        with mock.patch.multiple(edit, run_cmd=self.fake(placed), edit_prepare=self.prepared_copy(),
                                 edit_check=lambda run, label: {"acceptance": {"blocking": []}},
                                 print_edit_summary=lambda run, rep: None):
            self.call(edit.cmd_place, spec=str(spec), label="pl", force=False)
        self.assertEqual(self.edit_report("pl")["place"], {"spec": str(spec.resolve()), **placed})

    def test_fillet(self):
        (self.run_dir / "critical-nets.json").write_text(json.dumps({"nets": {}}))
        result = {"radius_mm": 0.5, "min_radius_mm": 0.1, "corners_90": 3, "filleted": 0, "radius_shrunk": 0,
                  "smallest_radius_mm": None, "left_sharp": {"short_legs": 3}, "left_sharp_total": 3,
                  "consumed_legs_removed": 0, "other_bends": 0, "filleted_corners": []}
        with mock.patch.multiple(fillet, run_cmd=self.fake(result), edit_prepare=self.prepared_copy(),
                                 strict_raise=lambda run, root: set(),
                                 strict_baseline=lambda run, checks: {"violations": [], "raised": [],
                                                                      "not_raised": []},
                                 _strict_drc=lambda *a: {}, edit_check=lambda run, label: {"acceptance": {"blocking": []}},
                                 print_edit_summary=lambda run, rep: None):
            self.call(fillet.cmd_fillet, radius=0.5, min_radius=0.1, label="fl", force=False)
        got = self.edit_report("fl")["fillet"]
        self.assertEqual((got["corners_90"], got["left_sharp"], got["left_sharp_total"]), (3, {"short_legs": 3}, 3))


if __name__ == "__main__":
    unittest.main()
