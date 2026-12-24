"""Writers and copies never write through a link planted at their target: a hard link or symlink there is replaced
as a name, and its other names keep their content (reports, candidate copies, DSN files, kicad_ops outputs, the
pdftotext shim). Synthetic runs; no KiCad needed."""
import argparse
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
from kai import core, dsn, history, lifecycle, profiles, report, routing  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.core import sha256_file  # noqa: E402

DSN = ('(pcb "b.dsn"\n  (structure\n    (layer F.Cu))\n  (library\n    (image "R"\n      (outline (path signal 0.1 0 0 1 1))\n'
       '      (pin Rect 1 0 0)))\n  (network\n    (net "A"\n      (pins R1-1))\n    (net "B"\n      (pins R1-2))\n'
       '    (class "kicad_default" "A" "B"\n      (circuit (use_via "Via"))))\n)\n')


def junction(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.victim = self.outside / "victim.txt"
        self.victim.write_text("victim")

    def plant(self, path: Path) -> None:
        """A hard link to the victim at `path` (an old file there is replaced)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(path):
            path.unlink()
        os.link(self.victim, path)

    def assert_untouched(self, *paths: Path) -> None:
        self.assertEqual(self.victim.read_text(), "victim")
        for p in paths:
            self.assertEqual(os.stat(p).st_nlink, 1, p)  # a new file of its own
        self.assertEqual(os.stat(self.victim).st_nlink, 1)

    def make_run(self) -> Path:
        run = self.root / "runs" / "20260101-000000-t"
        for tree in ("work", "original"):
            (run / tree / "p").mkdir(parents=True)
            for name, text in (("p.kicad_pcb", f"pcb-{tree}"), ("p.kicad_pro", "{}"), ("p.kicad_sch", "sch")):
                (run / tree / "p" / name).write_text(text)
        (run / "reports").mkdir()
        (run / "run.json").write_text(json.dumps({
            "name": "t", "created": "2026-01-01T00:00:00", "source_project": str(self.root / "src" / "p.kicad_pro"),
            "project_rel_dir": "p", "project_name": "p", "copied_dirs": ["p"], "accepted": []}))
        p = mock.patch.object(runmod, "RUNS", run.parent)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)
        return run


class CoreTest(Base):
    def test_copy_file_replaces_a_planted_link(self):
        src = self.root / "src.txt"
        src.write_text("new")
        dst = self.root / "d" / "dst.txt"
        self.plant(dst)
        core.copy_file(src, dst)
        self.assertEqual(dst.read_text(), "new")
        self.assert_untouched(dst)
        os.chmod(src, 0o444)
        core.copy_file(src, dst, writable=False)  # onto a file, keeping src's read-only mode
        self.assertFalse(os.stat(dst).st_mode & 0o200)
        core.copy_file(src, dst)  # onto a read-only file: made writable
        self.assertTrue(os.stat(dst).st_mode & 0o200)
        self.assertEqual(sorted(p.name for p in dst.parent.iterdir()), ["dst.txt"])  # no temp file left
        os.chmod(src, 0o666)
        os.chmod(dst, 0o666)

    def test_write_bytes_and_fresh_output(self):
        out = self.root / "run" / "reports" / "facts.json"
        self.plant(out)
        core.write_bytes(out, b"{}")
        self.assert_untouched(out)
        self.plant(out)
        self.assertEqual(core.fresh_output(out, self.root / "run"), out)
        self.assertFalse(os.path.lexists(out))  # the planted name is gone; the tool creates a new file
        self.assert_untouched()
        out.write_text("board")  # a board rewritten in place is kept, if it is a plain file of its own
        self.assertEqual(core.fresh_output(out, self.root / "run", keep=True).read_text(), "board")
        self.plant(out)
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            core.fresh_output(out, self.root / "run", keep=True)
        self.assertIn("is a hard link", err.getvalue())
        out.unlink()
        junction(self.outside, self.root / "run" / "scratch")
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            core.fresh_output(self.root / "run" / "scratch" / "x.json", self.root / "run")
        self.assertIn("without a link or junction", err.getvalue())
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["victim.txt"])

    def test_copy_tree_onto_an_existing_tree_replaces_planted_links(self):
        src = self.root / "src"
        (src / "p").mkdir(parents=True)
        (src / "p" / "a.kicad_sch").write_text("a")
        self.plant(self.root / "dst" / "p" / "a.kicad_sch")
        runmod._copy_tree(src, self.root / "dst")
        self.assertEqual((self.root / "dst" / "p" / "a.kicad_sch").read_text(), "a")
        self.assert_untouched(self.root / "dst" / "p" / "a.kicad_sch")


class DsnTest(Base):
    def test_dsn_edits_replace_a_planted_link(self):
        board = self.root / "cand" / "_route" / "board.dsn"
        board.parent.mkdir(parents=True)
        for edit in (dsn.dsn_strip_outlines, lambda p: dsn.dsn_set_snap_angle(p, 90),
                     lambda p: dsn.dsn_exclude_nets(p, exclude={"B"}, keep_as_class={"B"})):
            with self.subTest(edit=edit):
                board.write_text(DSN)
                other = self.outside / "other.dsn"  # the DSN shares its file with one outside
                if other.exists():
                    other.unlink()
                os.link(board, other)
                edit(board)
                self.assertEqual(other.read_text(), DSN)
                self.assertNotEqual(board.read_text(), DSN)
                self.assertEqual(os.stat(board).st_nlink, 1)


def checked_before(run: runmod.Run):
    """Run.resolve answers with `run`, checked (tree scan included) before a link was planted: a link planted
    after the check, while the command runs, is what the writers themselves must withstand."""
    return mock.patch.object(runmod.Run, "resolve", lambda ref: run)


class RunWritersTest(Base):
    def test_report_and_profile_notes(self):
        run = self.make_run()
        self.plant(run / "reports" / "REPORT.md")
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):  # the tree scan refuses it
            report.cmd_report(argparse.Namespace(run=str(run)))
        self.assertIn("reports/REPORT.md is a hard link", err.getvalue())
        (run / "reports" / "REPORT.md").unlink()
        checked = runmod.Run(run)
        self.plant(run / "reports" / "REPORT.md")
        with checked_before(checked), mock.patch.object(report, "tool_versions", return_value={}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(report.cmd_report(argparse.Namespace(run=str(run))), 0)
        self.assertTrue((run / "reports" / "REPORT.md").read_text(encoding="utf-8").startswith("# kai run report"))
        self.assert_untouched(run / "reports" / "REPORT.md")
        notes = run / "profile-notes.md"
        self.plant(notes)
        profiles.apply_profile(run, {}, "default")
        self.assertIn("profile chain", notes.read_text(encoding="utf-8"))
        self.assert_untouched(notes)

    def test_report_separates_creation_versions_from_current_runtime(self):
        run = self.make_run()
        metadata = json.loads((run / "run.json").read_text())
        metadata["tools"] = {"kicad_tools": "created-version"}
        (run / "run.json").write_text(json.dumps(metadata), encoding="utf-8")
        original_metadata = (run / "run.json").read_bytes()
        with mock.patch.object(report, "tool_versions", return_value={"kicad_tools": "current-version"}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(report.cmd_report(argparse.Namespace(run=str(run))), 0)
        text = (run / "reports" / "REPORT.md").read_text(encoding="utf-8")
        creation = next(line for line in text.splitlines() if line.startswith("- Tools at run creation"))
        current = next(line for line in text.splitlines() if line.startswith("- Tools at report generation"))
        self.assertIn("created-version", creation)
        self.assertNotIn("current-version", creation)
        self.assertIn("current-version", current)
        self.assertIn("2026-01-01", creation)
        self.assertEqual((run / "run.json").read_bytes(), original_metadata)

    def test_report_retains_saved_evidence_when_runtime_probe_is_unavailable(self):
        run = self.make_run()
        metadata = json.loads((run / "run.json").read_text())
        metadata["tools"] = {"kicad_tools": "created-version"}
        (run / "run.json").write_text(json.dumps(metadata), encoding="utf-8")
        original_metadata = (run / "run.json").read_bytes()
        with mock.patch.object(report, "tool_versions", side_effect=FileNotFoundError("missing kicad-cli")), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(report.cmd_report(argparse.Namespace(run=str(run))), 0)
        text = (run / "reports" / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("created-version", text)
        current = next(line for line in text.splitlines() if line.startswith("- Tools at report generation"))
        self.assertIn("unavailable", current)
        self.assertIn("missing kicad-cli", current)
        self.assertEqual((run / "run.json").read_bytes(), original_metadata)

    def test_report_marks_cached_work_metrics_historical_after_accept(self):
        run = self.make_run()
        metadata = json.loads((run / "run.json").read_text())
        metadata["accepted"] = [{"candidate": "002-new", "reason": "validated newer board"}]
        (run / "run.json").write_text(json.dumps(metadata), encoding="utf-8")
        (run / "work" / "p" / "p.kicad_pcb").write_text("newer accepted board")
        comparison = [
            {"id": "work(current)", "ok": True, "unconnected": 220, "drc_errors": None,
             "drc_warnings": None, "parity": 0, "length_mm": 70.733, "vias": 4,
             "mean_detour": 0.775, "width_violations": 0, "integrity": True, "seconds": 0},
            {"id": "001-failed", "ok": False, "unconnected": None, "drc_errors": None,
             "drc_warnings": None, "parity": None, "length_mm": None, "vias": None,
             "mean_detour": None, "width_violations": None, "integrity": None, "seconds": 0.9},
        ]
        (run / "reports" / "comparison.json").write_text(json.dumps(comparison), encoding="utf-8")
        (run / "reports" / "final.json").write_text(json.dumps({
            "at": "2026-01-01T01:00:00",
            "verdict": {"status": "FAIL", "reasons": ["unconnected items: 220"],
                        "notes": ["PCB differs from the original"]}}), encoding="utf-8")
        candidate = run / "candidates" / "001-failed"
        candidate.mkdir(parents=True)
        (candidate / "candidate.json").write_text(json.dumps({
            "id": "001-failed", "engine": "grid",
            "route": {"ok": False, "seconds": 0.9, "error": "router failed"}}), encoding="utf-8")
        evidence = {p: p.read_bytes() for p in run.rglob("*") if p.is_file()}
        with mock.patch.object(report, "tool_versions", return_value={}), redirect_stdout(io.StringIO()):
            self.assertEqual(report.cmd_report(argparse.Namespace(run=str(run))), 0)
        text = (run / "reports" / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("| work(historical baseline) | True | 220 | None | None | 0 | 70.733 | 4 |", text)
        self.assertNotIn("| work(current) |", text)
        self.assertIn("not verified against the current work files", text)
        self.assertIn("2026-01-01T01:00:00", text)
        self.assertIn("Final verdict: FAIL", text)
        self.assertIn("unconnected items: 220", text)
        self.assertIn("PCB differs from the original", text)
        self.assertIn("| 001-failed | False | None |", text)
        self.assertIn("error: router failed", text)
        self.assertIn("unverified experiments", text)
        self.assertIn("ACCEPTED `002-new`", text)
        for path, before in evidence.items():
            self.assertEqual(path.read_bytes(), before, path)

    def test_accept_and_rollback_copies(self):
        run_dir = self.make_run()
        cand = run_dir / "candidates" / "001-x" / "project" / "p" / "p.kicad_pcb"
        cand.parent.mkdir(parents=True)
        cand.write_text("pcb-routed")
        work_pcb = run_dir / "work" / "p" / "p.kicad_pcb"
        run = runmod.Run(run_dir)
        self.plant(work_pcb)  # after the check: the work board shares its file with one outside the run
        with redirect_stderr(io.StringIO()):
            entry = history.accept_candidate(run, {"id": "001-x"}, "test",
                                             {"cand_pcb": str(cand), "cand_pcb_sha256": sha256_file(cand)})
        self.assertEqual(work_pcb.read_text(), "pcb-routed")
        self.assertEqual((Path(entry["snapshot"]) / "p.kicad_pcb").read_text(), "victim")  # snapshot: a copy
        self.assert_untouched(work_pcb, Path(entry["snapshot"]) / "p.kicad_pcb")
        self.plant(work_pcb)
        history._atomic_copy(run_dir / "original" / "p" / "p.kicad_pcb", work_pcb)  # rollback's copy
        self.assertEqual(work_pcb.read_text(), "pcb-original")
        self.assert_untouched(work_pcb)

    def test_candidate_mirror_and_restored_board(self):
        run_dir = self.make_run()
        run = runmod.Run(run_dir)
        project = run_dir / "candidates" / "001-x" / "project"
        for name in ("p.kicad_sch", "p.kicad_pcb"):
            self.plant(project / "p" / name)
        routing._mirror_project(run, project)  # what reevaluate does on an existing candidate
        self.assertEqual((project / "p" / "p.kicad_sch").read_text(), "sch")
        routing.write_bytes(project / "p" / "p.kicad_pcb", b"routed")  # reevaluate restores its board this way
        self.assertEqual((project / "p" / "p.kicad_pcb").read_bytes(), b"routed")
        self.assert_untouched(project / "p" / "p.kicad_sch", project / "p" / "p.kicad_pcb")

    def test_kicad_ops_outputs_are_fresh(self):
        run_dir = self.make_run()
        seen = {}

        def fake_facts(pcb, out):  # kicad_ops facts would open `out` for writing here
            seen["exists"] = os.path.lexists(out)
            raise SystemExit(0)

        out = run_dir / "reports" / "facts-original.json"
        checked = runmod.Run(run_dir)
        self.plant(out)
        with checked_before(checked), mock.patch.object(history, "board_facts", fake_facts), \
                mock.patch.object(history, "critical_set", lambda r: set()), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            history.cmd_optimize(argparse.Namespace(run=str(run_dir), nets="A"))
        self.assertFalse(seen["exists"])  # the planted link was removed before the tool would write
        self.assert_untouched()


class PdfShimTest(Base):
    def load(self):
        spec = importlib.util.spec_from_file_location("pdfshim_wt", SRC / "kai" / "pdfshim.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_cache_entries_and_outputs_replace_planted_links(self):
        mod = self.load()
        entry = self.root / "cache" / "abc" / "1.txt"
        self.plant(entry)
        mod._publish(entry, "page text")
        self.assertEqual(entry.read_text(encoding="utf-8"), "page text")
        out = self.root / "out.txt"
        self.plant(out)
        mod._write("all text", str(out))
        self.assertEqual(out.read_text(encoding="utf-8"), "all text")
        self.assert_untouched(entry, out)
        self.assertEqual(sorted(p.name for p in entry.parent.iterdir()), ["1.txt"])


class NetlistDiffTest(Base):
    def test_kai_diff_json_exposes_structured_content_and_legacy_text(self):
        from kai import schematic
        run = self.make_run()
        core.write_json(run / "reports" / "netlist-original.parsed.json", {"components": [], "nets": []})
        core.write_json(run / "reports" / "netlist-work.parsed.json", {
            "components": [{"ref": "R2", "value": "10k", "footprint": "", "mpn": "", "lcsc": "",
                            "manufacturer": "", "dnp": False, "fields": {}, "properties": {}}],
            "nets": [],
        })
        for flag in (True, False, None):
            args = argparse.Namespace(run=str(run))
            if flag is not None:
                args.json = flag
            with mock.patch.object(schematic, "run_netlist"), \
                    mock.patch.object(schematic, "run_cmd", side_effect=AssertionError("in-process diff")), \
                    mock.patch.object(schematic, "print_json") as output, \
                    redirect_stdout(io.StringIO()) as text:
                self.assertEqual(schematic.cmd_diff(args), 0)
            if flag:
                payload = output.call_args.args[0]
                self.assertEqual(payload["components_added"], ["R2"])
                self.assertTrue(payload["ok"])
                self.assertEqual(Path(payload["result"]), run / "reports" / "schematic-diff.json")
                self.assertEqual(text.getvalue(), "")
            else:
                output.assert_not_called()
                self.assertEqual(
                    text.getvalue(),
                    "components added=1 removed=0 changed=0 pins_reconnected=0\ncomponents_added: R2\n",
                )

    def test_json_output_replaces_a_planted_link(self):
        spec = importlib.util.spec_from_file_location("netlist_diff_wt", SRC / "kai" / "kicad_scripts" / "netlist_diff.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        xml = self.root / "n.xml"
        xml.write_text('<export><components><comp ref="R1"><value>1k</value></comp></components><nets/></export>')
        out = self.root / "reports" / "schematic-diff.json"
        self.plant(out)  # kai diff removes it first (fresh_output); the script itself replaces it too
        with redirect_stdout(io.StringIO()):
            self.assertEqual(mod.main([str(xml), str(xml), "--json", str(out)]), 0)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["components_added"], [])
        self.assert_untouched(out)
        self.assertEqual(sorted(p.name for p in out.parent.iterdir()), ["schematic-diff.json"])


class SourcePathTest(Base):
    def test_hazardous_source_paths_are_never_touched(self):
        run = self.make_run()
        meta = json.loads((run / "run.json").read_text())
        meta["source_project"] = "\\\\kai-unc-test.invalid\\share\\p.kicad_pro"
        (run / "run.json").write_text(json.dumps(meta))
        seen = []

        def spy(fn):
            def wrapper(p, *a, **k):
                seen.append(str(p))
                return fn(p, *a, **k)
            return wrapper

        with mock.patch.object(os, "stat", spy(os.stat)), mock.patch.object(os.path, "realpath", spy(os.path.realpath)), \
                mock.patch.object(os.path, "exists", spy(os.path.exists)):
            info = lifecycle.run_info(run)
            same = lifecycle._same_file(meta["source_project"], "\\\\kai-unc-test.invalid\\share\\p.kicad_pro")
        self.assertIsNone(info["source_exists"])
        self.assertTrue(same)
        self.assertEqual([s for s in seen if "kai-unc-test" in s], [])


if __name__ == "__main__":
    unittest.main()
