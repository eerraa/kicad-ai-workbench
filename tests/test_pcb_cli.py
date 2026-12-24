"""kai pcb command family (P10) through its handlers on a fresh parser; expected values are hand-derived."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from kai import core, lifecycle, pcb, pcb_io, pcb_query  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.run import Run  # noqa: E402
import test_pcb_query as synthetic  # noqa: E402  (P3's synthetic canonical geometry)
from test_acceptance import kboard, kfp, kicad_run, kseg, uid  # noqa: E402

KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()


def parser():
    p = argparse.ArgumentParser(prog="kai")
    pcb.add_parser(p.add_subparsers(dest="cmd", required=True))
    return p


def kai_pcb(*argv):
    """(exit code, stdout, stderr) of `kai pcb ...` through the handler cli.main would dispatch to."""
    a = parser().parse_args(["pcb", *map(str, argv)])
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")  # print_json reconfigures stdout
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = a.fn(a)
        except SystemExit as exc:
            code = exc.code
    out.flush()
    return code, out.buffer.getvalue().decode("utf-8"), err.getvalue()


def tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): core.sha256_file(p) for p in sorted(root.rglob("*")) if p.is_file()}


def changed(before: dict, after: dict) -> list:
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


class TempRun:
    def make_run(self, board="", name="20260101-000000-pcb"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.outside = Path(tmp.name)
        runs = self.outside / "runs"
        runs.mkdir()
        patch = mock.patch.object(runmod, "RUNS", runs)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, None)
        project = {"p.kicad_pcb": board or kboard(), "p.kicad_pro": "{}"}
        run_dir = kicad_run(runs, name, project, project)
        (run_dir / "scratch").mkdir()
        return Run(run_dir)

    def outputs(self, run, command):
        return sorted((run.path / "scratch" / "pcb").glob(command + "-*")) if (run.path / "scratch/pcb").exists() \
            else []


class HandlerTest(TempRun, unittest.TestCase):
    """No KiCad: P3's synthetic geometry (net SIG: segment uid 0x28 and arc uid 0x29, both on F.Cu)."""

    def setUp(self):
        self.run = self.make_run()
        self.geometry = self.run.path / "scratch" / "g.json"
        self.geometry.write_text(json.dumps(synthetic.geometry()), encoding="utf-8")

    def test_query_holds_the_run_lock_and_writes_its_result_into_scratch_pcb(self):
        held = []
        real = pcb_query.query

        def query(*args, **kw):
            held.append(lifecycle.holds_lock(self.run.path))
            return real(*args, **kw)
        with mock.patch.object(pcb_query, "query", query):
            code, out, err = kai_pcb("query", self.run.path, "--geometry", "scratch/g.json", "--fills", "saved",
                                     "--nets", "SIG", "--kinds", "tracks")
        self.assertEqual(code, 0, err)
        self.assertEqual(held, [True])
        self.assertFalse(lifecycle.holds_lock(self.run.path))
        summary = json.loads(out)
        self.assertEqual(summary["counts"], {"tracks": 2})
        self.assertEqual(len(summary["listing"]), 2)
        folder, = self.outputs(self.run, "query")
        self.assertEqual(Path(summary["result"]), folder / "result.json")
        result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(sorted(i["id"] for i in result["data"]["items"]), [uid(0x28), uid(0x29)])
        self.assertEqual(len((folder / "listing.txt").read_text(encoding="utf-8").splitlines()), 2)

    def test_inferred_fills_keep_malformed_input_inside_the_guarded_result(self):
        self.geometry.write_text("{}", encoding="utf-8")
        for command in ("query", "render"):
            with self.subTest(command=command):
                code, out, err = kai_pcb(command, self.run.path, "--geometry", self.geometry)
                self.assertEqual(code, 1, err)
                result = json.loads(Path(json.loads(out)["result"]).read_text(encoding="utf-8"))
                self.assertFalse(result["ok"])
                self.assertEqual(result["completeness"], "error")
                self.assertTrue(result["errors"])

    def test_a_non_ok_result_is_written_and_exits_1(self):
        code, out, _ = kai_pcb("query", self.run.path, "--geometry", self.geometry, "--fills", "saved",
                               "--nets", "NOPE")
        self.assertEqual(code, 1)
        summary = json.loads(out)
        self.assertEqual((summary["ok"], summary["completeness"]), (False, "error"))
        folder, = self.outputs(self.run, "query")
        self.assertFalse(json.loads((folder / "result.json").read_text(encoding="utf-8"))["ok"])

    def test_delta_and_rebase_publish_run_local_artifacts_without_changing_work(self):
        from test_pcb_patch import saved_geometry, snapshot
        base = saved_geometry()
        new = saved_geometry()
        new["tracks"][0]["net"] = "GND"
        new["provenance"]["input_hashes"]["board"] = "c" * 64
        for label, geometry in (("base", base), ("new", new)):
            (self.run.path / "scratch" / f"{label}.json").write_text(
                json.dumps(snapshot(geometry)), encoding="utf-8")
        before = tree(self.run.tree("work"))
        code, out, err = kai_pcb("delta", self.run.path, "--base", "scratch/base.json",
                                 "--new", "scratch/new.json")
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertTrue(summary["ok"])
        exported, = summary["files"]
        self.assertTrue(Path(exported).is_relative_to(self.run.path / "scratch" / "pcb"))
        self.assertEqual(json.loads(Path(exported).read_text())["schema"], "kai.pcb-delta/2")
        code, out, err = kai_pcb("rebase", self.run.path, "--spec", exported, "--onto", "scratch/base.json")
        self.assertEqual(code, 0, err)
        rebased = json.loads(Path(json.loads(out)["files"][0]).read_text())
        self.assertEqual(rebased["after"]["tracks"][0]["net"], "GND")
        self.assertEqual(tree(self.run.tree("work")), before)

    def test_delta_publication_failure_keeps_outer_operation_evidence(self):
        from test_pcb_patch import saved_geometry, snapshot
        base, new = saved_geometry(), saved_geometry()
        new["tracks"][0]["net"] = "GND"
        new["provenance"]["input_hashes"]["board"] = "c" * 64
        for label, geometry in (("base", base), ("new", new)):
            (self.run.path / "scratch" / f"{label}.json").write_text(
                json.dumps(snapshot(geometry)), encoding="utf-8")
        write_json = core.write_json

        def publish(path, value):
            if Path(path).name == "result.json":
                raise OSError("result publication interrupted")
            return write_json(path, value)

        with mock.patch.object(core, "write_json", side_effect=publish), \
                self.assertRaisesRegex(OSError, "result publication interrupted"):
            kai_pcb("delta", self.run.path, "--base", "scratch/base.json", "--new", "scratch/new.json")
        receipts = list((self.run.path / "scratch" / "operations").glob("*/operation.json"))
        self.assertEqual(len(receipts), 1)
        receipt = core.read_json(receipts[0])
        self.assertEqual(receipt["terminal"]["outcome"], "failed")
        self.assertEqual(receipt["stages"][-1]["name"], "result_publication")
        self.assertEqual(receipt["stages"][-1]["outcome"], "failed")
        self.assertTrue(any(stage["name"] == "verification" and stage["outcome"] == "completed"
                            for stage in receipt["stages"]))
        self.assertEqual(self.outputs(self.run, "delta"), [])

    def test_query_render_default_fills_and_explicit_missing_state(self):
        for mode, state in (("both", "saved"), ("saved", "saved"), ("refill", "refilled")):
            g = synthetic.geometry()
            g["provenance"]["fill_mode"] = mode
            if mode != "both":
                missing = "refilled" if mode == "saved" else "saved"
                for kind in ("pads", "vias"):
                    for item in g[kind]:
                        item["copper_by_fill"][missing] = None
                for item in g["zones"]:
                    item["fills"][missing] = None
            self.geometry.write_text(json.dumps(g), encoding="utf-8")
            for command in ("query", "render"):
                args = ["--formats", "svg"] if command == "render" else []
                code, out, err = kai_pcb(command, self.run.path, "--geometry", self.geometry, *args)
                self.assertEqual(code, 0, err)
                result = json.loads(Path(json.loads(out)["result"]).read_text(encoding="utf-8"))
                self.assertEqual(result["data"]["fills"], state)
            if mode != "both":
                code, out, _ = kai_pcb("query", self.run.path, "--geometry", self.geometry, "--fills", missing)
                self.assertEqual(code, 1)
                self.assertFalse(json.loads(out)["ok"])

    def test_path_writes_a_highlight_that_render_draws(self):
        run = self.make_run()
        g = synthetic.geometry()  # a second SIG pad at (13, 14) and a track from U1.1 (5, 5) complete the net
        g["pads"].append(synthetic.pad(6, synthetic.SW1, "2", "SIG", (13, 14), {"F.Cu": [
            synthetic.rect(12.5, 13.5, 13.5, 14.5)]}))
        g["tracks"].append(synthetic.seg(43, (5, 5), (10, 10), "SIG"))
        write(run, "scratch/g.json", g)
        write(run, "scratch/path.json", {"schema": "kai.pcb-path/1", "sources": [{"ref": "U1", "pad": "1"}],
                                         "targets": "other_components"})
        code, out, err = kai_pcb("path", run.path, "--geometry", "scratch/g.json", "--spec", "scratch/path.json",
                                 "--fills", "saved")
        self.assertEqual(code, 0, err + out)
        summary = json.loads(out)
        self.assertAlmostEqual(summary["summary"]["first_contact"]["total_mm"], 5 * 2 ** 0.5 + 5)
        self.assertEqual([Path(f).name for f in summary["files"]], ["highlight.json"])
        code, out, err = kai_pcb("render", run.path, "--geometry", "scratch/g.json", "--formats", "svg",
                                 "--highlight", summary["files"][0])
        self.assertEqual(code, 0, err + out)
        data = json.loads(Path(json.loads(out)["result"]).read_text(encoding="utf-8"))["data"]
        self.assertEqual(data["highlight"], {"ids": [uid(6)], "not_drawn": [], "polylines": 1})
        write(run, "scratch/path.json", {"schema": "kai.pcb-path/1", "targets": "other_components"})
        code, _, err = kai_pcb("path", run.path, "--geometry", "scratch/g.json", "--spec", "scratch/path.json",
                               "--fills", "saved")
        self.assertEqual((code, len(self.outputs(run, "path"))), (2, 1))

    def test_explicit_singular_kind_aliases(self):
        aliases = {"track": "tracks", "via": "vias", "pad": "pads", "footprint": "footprints",
                   "zone": "zones", "non_copper_pad": "non_copper_pads", "copper_graphic": "copper_graphics"}
        for alias, canonical in aliases.items():
            code, out, err = kai_pcb("query", self.run.path, "--geometry", self.geometry,
                                     "--fills", "saved", "--kinds", alias)
            self.assertEqual(code, 0, err)
            self.assertEqual(set(json.loads(out)["counts"]), {canonical})

    def test_courtyard_render_uses_only_requested_layer(self):
        code, out, err = kai_pcb("render", self.run.path, "--geometry", self.geometry,
                                 "--fills", "saved", "--layers", "B.CrtYd", "--formats", "svg")
        self.assertEqual(code, 0, err)
        result = json.loads(Path(json.loads(out)["result"]).read_text(encoding="utf-8"))
        self.assertEqual(result["data"]["counts"]["footprints"], 1)
        svg = Path(json.loads(out)["files"][0]).read_text(encoding="utf-8")
        self.assertIn("SW1", svg)
        self.assertNotIn('"U1"', svg)

    def test_coverage_prints_one_json_value_with_the_not_assessed_lines(self):
        spec = {"schema": "kai.pcb-coverage/1", "fills": "saved", "reference_nets": ["GND"], "launch_mm": 0.5,
                "items": [{"nets": ["SIG"], "layer": "F.Cu", "reference_layer": "B.Cu"}]}
        before = tree(self.run.path / "work")
        code, out, err = kai_pcb("coverage", self.run.path, "--geometry", self.geometry,
                                 "--spec", write(self.run, "scratch/coverage.json", spec))
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertEqual(summary["summary"]["rows"], {"computed": 1})
        self.assertEqual((len(summary["listing"]), len(summary["not_assessed"])), (1, 4))
        self.assertEqual(tree(self.run.path / "work"), before)

        del spec["items"][0]["reference_layer"]  # never inferred: refused before an output folder exists
        code, out, err = kai_pcb("coverage", self.run.path, "--geometry", self.geometry,
                                 "--spec", write(self.run, "scratch/coverage.json", spec))
        self.assertEqual((code, out), (2, ""), err)
        self.assertEqual(len(self.outputs(self.run, "coverage")), 1)

    def test_diff_timeouts_publish_non_ok_results(self):
        from test_pcb_drc_diff import report
        drc = self.run.path / "scratch" / "drc.json"
        drc.write_text(json.dumps(report()), encoding="utf-8")
        commands = [
            ("diff", "--base", self.geometry, "--new", self.geometry,
             "--base-fills", "saved", "--new-fills", "saved"),
            ("drc-diff", "--base-report", drc, "--new-report", drc)]
        for command, *args in commands:
            with mock.patch("kai.pcb_query.time.perf_counter", side_effect=[0, 2, 2]):
                code, out, err = kai_pcb(command, self.run.path, *args, "--timeout", "1")
            self.assertEqual(code, 1, err)
            self.assertEqual((json.loads(out)["ok"], json.loads(out)["completeness"]), (False, "timed_out"))

    def test_inputs_outside_the_run_are_refused_before_anything_is_written(self):
        outside = self.outside / "g.json"
        outside.write_text(self.geometry.read_text(encoding="utf-8"), encoding="utf-8")
        before = tree(self.run.path)
        code, _, err = kai_pcb("query", self.run.path, "--geometry", outside, "--fills", "saved")
        self.assertEqual(code, 2)
        self.assertIn("outside run", err)
        self.assertEqual(changed(before, tree(self.run.path)), [])
        self.assertEqual(self.outputs(self.run, "query"), [])

    def test_a_path_outside_the_run_is_refused_before_any_lookup_follows_a_link(self):
        # Run.resolve already refuses a run holding any link; an outside path must not be looked up either.
        from test_library import junction
        target = self.outside / "elsewhere"
        target.mkdir()
        (target / "g.json").write_text(self.geometry.read_text(encoding="utf-8"), encoding="utf-8")
        link = self.outside / "j"
        junction(target, link)
        cwd = os.getcwd()
        os.chdir(self.outside)  # "j/g.json" names the linked file from the current folder
        self.addCleanup(os.chdir, cwd)
        below = os.path.normcase(str(link) + os.sep)
        touched = []

        def spy(real):
            def call(p, *args, **kw):
                if os.path.normcase(os.path.abspath(p)).startswith(below):
                    touched.append(str(p))
                return real(p, *args, **kw)
            return call
        with mock.patch("os.stat", spy(os.stat)), mock.patch("os.path.isdir", spy(os.path.isdir)), \
                mock.patch("os.path.exists", spy(os.path.exists)), mock.patch("os.path.isfile", spy(os.path.isfile)):
            for value, why in ((link / "g.json", "outside run"), ("j/g.json", "input does not exist")):
                with self.subTest(value=value):
                    code, _, err = kai_pcb("query", self.run.path, "--geometry", value, "--fills", "saved")
                    self.assertEqual(code, 2)
                    self.assertIn(why, err)  # the relative name only counts from the run folder
        self.assertEqual(touched, [])  # nothing below the junction was looked up through it
        self.assertEqual(self.outputs(self.run, "query"), [])

    def test_a_failure_while_publishing_leaves_no_output_folder(self):
        real = core.write_text

        def write_text(path, text, *args, **kw):
            if Path(path).name == "listing.txt":
                raise OSError("disk full")
            return real(path, text, *args, **kw)
        with mock.patch.object(core, "write_text", write_text), self.assertRaisesRegex(OSError, "disk full"):
            kai_pcb("query", self.run.path, "--geometry", self.geometry, "--fills", "saved", "--nets", "SIG")
        self.assertEqual(self.outputs(self.run, "query"), [])  # no ok result.json without its listing

    def test_library_runs_are_refused_like_other_project_commands(self):
        meta = json.loads(self.run.meta_path.read_text(encoding="utf-8"))
        self.run.meta_path.write_text(json.dumps({**meta, "kind": "library"}), encoding="utf-8")
        before = tree(self.run.path)
        code, _, err = kai_pcb("connectivity", self.run.path, "--geometry", self.geometry, "--fills", "saved")
        self.assertEqual(code, 2)
        self.assertIn("library run", err)
        self.assertEqual(changed(before, tree(self.run.path)), [])

    def test_native_geodesic_without_a_registered_kernel_is_refused_before_anything_is_written(self):
        queries = self.run.path / "scratch" / "q.json"
        queries.write_text("{}", encoding="utf-8")
        before = tree(self.run.path)
        with mock.patch.object(core, "NATIVE_KERNELS", self.outside / "no-kernels.json"):
            code, _, err = kai_pcb("geodesic", self.run.path, "--geometry", self.geometry, "--queries", queries,
                                   "--backend", "native")
        self.assertEqual(code, 2)
        self.assertIn("--operation geodesic --register", err)
        self.assertEqual(changed(before, tree(self.run.path)), [])
        self.assertEqual(self.outputs(self.run, "geodesic"), [])

    def test_invalid_arguments_exit_2_before_the_handler(self):
        for argv in (("query", self.run.path, "--geometry", self.geometry, "--fills", "saved", "--window", "1,0,0,1"),
                     ("query", self.run.path, "--geometry", self.geometry, "--fills", "both"),
                     ("render", self.run.path, "--geometry", self.geometry, "--fills", "saved", "--px-per-mm", "0"),
                     ("build", self.run.path, "e1")):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                parser().parse_args(["pcb", *map(str, argv)])
            self.assertEqual(raised.exception.code, 2)


class EntryPointTest(TempRun, unittest.TestCase):
    """`kai pcb` through scripts/kai.py (cli.main's registration, dispatch and run lock) in a child process."""

    def test_query_through_the_kai_entry_point(self):
        run = self.make_run()
        (run.path / "scratch" / "g.json").write_text(json.dumps(synthetic.geometry()), encoding="utf-8")
        p = subprocess.run([sys.executable, "-X", "utf8", "-m", "kai", "pcb", "query",
                            run.path.name, "--geometry", "scratch/g.json", "--fills", "saved", "--nets", "SIG",
                            "--kinds", "tracks"], capture_output=True, text=True, encoding="utf-8", timeout=120,
                           cwd=REPO, env={**os.environ, "KAI_DATA_ROOT": str(self.outside)})
        self.assertEqual(p.returncode, 0, p.stderr)
        folder, = self.outputs(run, "query")
        self.assertEqual(Path(json.loads(p.stdout)["result"]), folder / "result.json")
        result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(i["id"] for i in result["data"]["items"]), [uid(0x28), uid(0x29)])
        self.assertFalse((run.path / ".kai-lock").exists())


# A two-layer 40 x 30 mm board (test_acceptance.kboard). Net A: R1.1 (10.5, 10) -> (10.5, 7) -> (20.5, 7) ->
# R2.1 (20.5, 10) plus a dangling segment (30, 5)-(34, 5); net B on B.Cu crosses A's (10.5, 7)-(20.5, 7) at
# (15, 7) at 90 degrees; net GND: R1.2 (9.5, 10) -> (9.5, 13) -> (19.5, 13) -> R2.2 (19.5, 10).
BOARD = kboard(kfp(1, "R1", 10, 10), kfp(2, "R2", 20, 10),
               kseg(0x100, "A", 10.5, 10, 10.5, 7), kseg(0x101, "A", 10.5, 7, 20.5, 7),
               kseg(0x102, "A", 20.5, 7, 20.5, 10), kseg(0x103, "A", 30, 5, 34, 5),
               kseg(0x104, "B", 15, 4, 15, 9, layer="B.Cu"),
               kseg(0x105, "GND", 9.5, 10, 9.5, 13), kseg(0x106, "GND", 9.5, 13, 19.5, 13),
               kseg(0x107, "GND", 19.5, 13, 19.5, 10))


def write(run, rel, value):
    path = run.path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return rel


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class WorkflowTest(TempRun, unittest.TestCase):
    """dump -> query, connectivity, crossings, geodesic -> build -> check (dump of the copy, diff), real KiCad."""

    def ok(self, *argv):
        code, out, err = kai_pcb(*argv)
        self.assertEqual(code, 0, err + out)
        summary = json.JSONDecoder().raw_decode(out)[0]  # build prints the edit summary after its JSON
        if "result" in summary and argv[0] != "build":
            result = json.loads(Path(summary["result"]).read_text(encoding="utf-8"))
            self.assertTrue(result["ok"], result["errors"])
            return summary, result
        return summary, None

    def test_dump_analyse_build_and_check(self):
        run = self.make_run(BOARD)
        work = run.project_files()["pcb"]
        work_before, outside_before = work.read_bytes(), tree(self.outside / "runs")
        run_before = tree(run.path)

        dump, _ = self.ok("dump", run.path, "--board", "work", "--fills", "saved")
        geometry = Path(dump["geometry"])
        self.assertEqual(geometry.parent.parent, run.path / "scratch" / "pcb")
        folder = geometry.parent.relative_to(run.path).as_posix()  # a dump folder stands for its result.json

        _, query = self.ok("query", run.path, "--geometry", folder, "--fills", "saved", "--nets", "A",
                           "--kinds", "tracks", "--window", "0,0,25,12")
        self.assertEqual(sorted(i["id"] for i in query["data"]["items"]), [uid(0x100), uid(0x101), uid(0x102)])

        _, conn = self.ok("connectivity", run.path, "--geometry", geometry, "--fills", "saved", "--nets", "A")
        self.assertEqual((conn["data"]["nets"]["A"]["pad_components"], conn["data"]["nets"]["A"]["islands"]), (1, 1))

        groups = write(run, "scratch/specs/groups.json",
                       {"groups": [{"name": "sig", "nets": ["A"]}], "layers": ["F.Cu", "B.Cu"], "exclude_nets": []})
        _, cross = self.ok("crossings", run.path, "--geometry", geometry, "--groups", groups)
        events = cross["data"]["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["sensitive"]["id"], events[0]["aggressor"]["id"]), (uid(0x101), uid(0x104)))
        self.assertEqual(cross["data"]["counts"]["centreline"], 1)

        queries = write(run, "scratch/specs/geodesic.json", {
            "model": "legacy-retm-4", "resolution": 0.05, "window": [8, 8, 22, 14], "net": "GND",
            "layers": ["F.Cu"], "fills": "saved", "transition_cost": 1.6,
            "queries": [{"sources": [{"ref": "R1", "pad": "2"}], "targets": [{"ref": "R2", "pad": "2"}]}]})
        _, geo = self.ok("geodesic", run.path, "--geometry", geometry, "--queries", queries)
        self.assertEqual(geo["parameters"]["backend"], {"name": "python"})
        distance = geo["data"]["queries"][0]["targets"][0]["distance_mm"]
        # Four-neighbour path inside the 0.2 mm wide L-shaped GND tracks, pad edge (y 10.25) to pad edge:
        # 2 x (12.9..13.1 - 10.25) + (9.4..9.6 -> 19.4..19.6) lies between 15.1 and 15.7 mm.
        self.assertTrue(15.1 <= distance <= 15.7, distance)

        delta = write(run, "scratch/specs/delta.json", {
            "schema": "kai.pcb-delta/1", "input_hashes": pcb_io.input_hashes(run, work), "new_nets": [],
            "operations": [{"op": "remove", "id": uid(0x103)}]})
        build, _ = self.ok("build", run.path, "clean", "--spec", delta)
        self.assertEqual(build["blocking"], [])
        self.assertEqual(build["changes"], 1)
        self.assertTrue((run.reports / "edit-clean.json").is_file())
        self.assertEqual(work.read_bytes(), work_before)

        after, _ = self.ok("dump", run.path, "--board", "edit:clean", "--fills", "saved", "--label", "after")
        _, diff = self.ok("diff", run.path, "--base", geometry, "--new", after["geometry"],
                          "--base-fills", "saved", "--new-fills", "saved")
        self.assertEqual([e["id"] for e in diff["data"]["identity"]["removed"]], [uid(0x103)])
        self.assertEqual(diff["data"]["identity"]["added"], [])
        _, conn = self.ok("connectivity", run.path, "--geometry", after["geometry"], "--fills", "saved",
                          "--nets", "A")
        self.assertEqual(conn["data"]["nets"]["A"]["islands"], 0)

        self.assertEqual(work.read_bytes(), work_before)
        writes = changed(run_before, tree(run.path))
        # Existing kai edit behaviour, not a kai pcb write: build -> edit.edit_check -> acceptance_gate ->
        # routing.baseline_record -> board.run_drc runs `kicad-cli pcb drc` on work/proj/p.kicad_pcb, and kicad-cli
        # writes the board's .kicad_prl view state beside it (kai treats .kicad_prl as KiCad side state).
        self.assertEqual([k for k in writes if not k.startswith(("scratch/", "tmp/", "reports/"))
                          and k not in (".kai-lock", "work/proj/p.kicad_prl")], [])
        self.assertEqual([k for k in changed(outside_before, tree(self.outside / "runs"))
                          if not k.startswith(run.path.name + "/")], [])


if __name__ == "__main__":
    unittest.main()
