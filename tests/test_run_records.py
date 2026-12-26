"""The whole-run link scan, the records kai trusts inside a run (snapshots and their sidecars, the source root,
candidate and snapshot folders) and paths checked before they are touched (a target below a junction in a run,
UNC sheet references, placement specs). Synthetic runs; no KiCad needed. Every test checks that nothing outside
the run was written or deleted, and the UNC tests that no UNC path was touched at all."""
import argparse
import builtins
import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import board, check_inputs, core, edit, history, lifecycle, project, routing  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.core import sha256_file  # noqa: E402

UNC = "\\\\kai-unc-test.invalid\\share"


class Capture(io.StringIO):
    def reconfigure(self, **_kw):  # core.print_json reconfigures sys.stdout
        pass


def junction(target: Path, link: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def unlink_junction(link: Path) -> None:
    os.rmdir(link) if os.name == "nt" else os.unlink(link)


def tree_state(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
            for p in sorted(root.rglob("*"))}


@contextlib.contextmanager
def never_touched(test: unittest.TestCase, needle: str = "kai-unc-test"):
    """Spies on the calls that stat, open, list or resolve a path; on exit, none may have named `needle`."""
    seen: list = []

    def spy(fn):
        def wrapper(*a, **k):
            if a:
                seen.append(str(a[0]))
            return fn(*a, **k)
        return wrapper
    with contextlib.ExitStack() as stack:
        for mod, name in ((os, "stat"), (os, "lstat"), (os, "scandir"), (os, "listdir"), (os.path, "realpath"),
                          (os.path, "exists"), (os.path, "lexists"), (os.path, "isdir"), (os.path, "isfile"),
                          (io, "open"), (builtins, "open")):
            stack.enter_context(mock.patch.object(mod, name, spy(getattr(mod, name))))
        yield seen
    test.assertEqual([s for s in seen if needle in s], [])


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.runs, self.archive = self.root / "runs", self.root / "archive"
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.victim = self.outside / "victim.txt"
        self.victim.write_text("victim")
        for p in (mock.patch.object(runmod, "RUNS", self.runs), mock.patch.object(project, "RUNS", self.runs),
                  mock.patch.object(lifecycle, "RUNS", self.runs), mock.patch.object(lifecycle, "ARCHIVE", self.archive),
                  mock.patch.object(project, "ARCHIVE", self.archive)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)
        self.src = self.root / "src"
        (self.src / "p").mkdir(parents=True)
        self.run_dir = self.runs / "20260101-000000-t"
        files = {"p.kicad_pcb": "pcb", "p.kicad_pro": "{}", "p.kicad_sch": "(kicad_sch)"}
        for tree in ("work", "original"):
            (self.run_dir / tree / "p").mkdir(parents=True)
        for name, text in files.items():
            for base in (self.src, self.run_dir / "original", self.run_dir / "work"):
                (base / "p" / name).write_text(text)
        (self.run_dir / "reports").mkdir()
        (self.run_dir / "source-manifest.json").write_text(json.dumps(
            [{"rel": f"p/{n}", "sha256": sha256_file(self.src / "p" / n)} for n in files]))
        (self.run_dir / "source-listing.json").write_text(json.dumps(
            {"dirs": ["p"], "paths": [f"p/{n}" for n in sorted(files)]}))
        self.write_meta({"name": "t", "created": "2026-01-01T00:00:00", "kind": "project",
                         "source_project": str(self.src / "p" / "p.kicad_pro"), "source_root": str(self.src),
                         "project_rel_dir": "p", "project_name": "p", "copied_dirs": ["p"], "accepted": []})
        self.outside_before = tree_state(self.outside)

    def tearDown(self):
        self.assertEqual(tree_state(self.outside), self.outside_before, "a file outside the run changed")

    def meta(self) -> dict:
        return json.loads((self.run_dir / "run.json").read_text(encoding="utf-8"))

    def write_meta(self, meta: dict) -> None:
        (self.run_dir / "run.json").write_text(json.dumps(meta))

    def dies(self, fn, *args, code: int = 2) -> str:
        with redirect_stderr(io.StringIO()) as err, redirect_stdout(Capture()), \
                self.assertRaises(SystemExit) as cm:
            fn(*args)
        self.assertEqual(cm.exception.code, code, err.getvalue())
        return err.getvalue()


class ScanTest(Base):
    """run.layout_errors walks the whole run on every resolve: a link anywhere, or a hard link outside the work
    project's datasheets/, refuses the run before any command acts on it."""

    def refused(self, text: str) -> None:
        self.assertIn(text, self.dies(runmod.Run, self.run_dir))

    def test_a_junction_anywhere_refuses_the_run(self):
        runmod.Run(self.run_dir)  # clean
        for rel in ("reports/edit-x", "reports/acceptance-001-c", "reports/final-rules", "candidates/001-c/project",
                    "work/p/sub", "snapshots/001-before-x", "scratch/edit/l/p", "original/p/deep/j"):
            with self.subTest(rel=rel):
                junction(self.outside, self.run_dir / rel)
                self.refused(f"{rel} is a link or junction")
                unlink_junction(self.run_dir / rel)
        runmod.Run(self.run_dir)

    def test_a_hard_link_outside_the_datasheets_refuses_the_run(self):
        for rel in ("reports/schematic-diff.json", "candidates/001-c/_route/freerouting.log", "work/p/sub/s.kicad_sch",
                    "tmp/x.txt", "original/p/datasheets/X1.pdf", "analysis/r/schematic.json"):
            with self.subTest(rel=rel):
                p = self.run_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                os.link(self.victim, p)
                self.refused(f"{rel} is a hard link shared with 1 other name(s)")
                p.unlink()
        runmod.Run(self.run_dir)

    def test_datasheet_hard_links_are_allowed_links_are_not(self):
        ds = self.run_dir / "work" / "p" / "datasheets"
        ds.mkdir()
        os.link(self.victim, ds / "X1.pdf")  # what schematic._link_datasheet leaves there
        runmod.Run(self.run_dir)
        junction(self.outside, ds / "j")
        self.refused("work/p/datasheets/j is a link or junction")
        unlink_junction(ds / "j")
        (ds / "X1.pdf").unlink()

    def test_close_never_writes_into_an_existing_archive_entry(self):
        junction(self.outside, self.archive / self.run_dir.name)
        dest = lifecycle._unique_archive(self.run_dir.name)
        self.assertEqual(dest.name, f"{self.run_dir.name}-2")
        self.assertEqual(list(dest.iterdir()), [])

    def test_board_outputs_are_checked_against_the_run(self):
        runmod.Run(self.run_dir)  # the active run: fresh_output's default root
        junction(self.outside, self.run_dir / "reports" / "j")  # planted after the check
        pcb = self.run_dir / "work" / "p" / "p.kicad_pcb"
        with mock.patch.object(board, "run_cmd") as run_cmd:
            self.assertIn("without a link or junction", self.dies(board.board_facts, pcb,
                                                                   self.run_dir / "reports" / "j" / "facts.json"))
            self.assertIn("without a link or junction", self.dies(board.run_drc, pcb, self.run_dir / "reports" / "j",
                                                                   "x"))
            core.set_active_run(None)  # no run: the output's folder itself must not be a link
            self.assertIn("is a link or junction", self.dies(board.board_facts, pcb,
                                                              self.run_dir / "reports" / "j" / "facts.json"))
        run_cmd.assert_not_called()
        unlink_junction(self.run_dir / "reports" / "j")


class RollbackRecordTest(Base):
    SNAP = "001-before-manual-x"

    def snapshot(self, side, recorded: str | None = None) -> Path:
        snap = self.run_dir / "snapshots" / self.SNAP
        snap.mkdir(parents=True, exist_ok=True)
        (snap / "p.kicad_pcb").write_text("pcb-snap")
        sidecar = snap.parent / f"{self.SNAP}.json"
        if side is not None:
            sidecar.write_text(json.dumps(side))
        meta = self.meta()
        meta["accepted"] = [{"candidate": "manual:x", "snapshot": recorded or str(snap), "at": "x", "reason": "r"}]
        self.write_meta(meta)
        return snap

    def rollback(self):
        return history.cmd_rollback(argparse.Namespace(run=str(self.run_dir), to=None, reason="test"))

    def test_a_valid_sidecar_restores(self):
        (self.run_dir / "work" / "p" / "new.txt").write_text("added by the edit")
        (self.run_dir / "work" / "p" / "newdir").mkdir()
        self.snapshot({"files": {"p.kicad_pcb": "p/p.kicad_pcb"}, "added": ["p/new.txt"],
                       "created_dirs": ["p/newdir"]})
        with redirect_stdout(Capture()):
            self.assertEqual(self.rollback(), 0)
        self.assertEqual((self.run_dir / "work" / "p" / "p.kicad_pcb").read_text(), "pcb-snap")
        self.assertFalse((self.run_dir / "work" / "p" / "new.txt").exists())
        self.assertFalse((self.run_dir / "work" / "p" / "newdir").exists())

    def test_a_tampered_sidecar_restores_and_deletes_nothing(self):
        work_pcb = self.run_dir / "work" / "p" / "p.kicad_pcb"
        ok = {"p.kicad_pcb": "p/p.kicad_pcb"}
        for what, side in (
                ("absolute work path", {"files": {"p.kicad_pcb": str(self.victim)}, "added": []}),
                ("work path with ..", {"files": {"p.kicad_pcb": "../../../outside/victim.txt"}, "added": []}),
                ("absolute snapshot path", {"files": {str(self.victim): "p/p.kicad_pcb"}, "added": []}),
                ("snapshot path with ..", {"files": {"../../../outside/victim.txt": "p/p.kicad_pcb"}}),
                ("added outside work", {"files": ok, "added": [str(self.victim)]}),
                ("created_dirs outside work", {"files": ok, "added": [], "created_dirs": [str(self.outside)]}),
                ("a drive-relative path", {"files": {"p.kicad_pcb": "C:p.kicad_pcb"}}),
                ("files not an object", {"files": [["p.kicad_pcb", "p/p.kicad_pcb"]]}),
                ("added not a list", {"files": ok, "added": str(self.victim)}),
                ("not an object", ["p.kicad_pcb"])):
            with self.subTest(what=what):
                self.snapshot(side)
                err = self.dies(self.rollback)
                self.assertIn("nothing was restored", err)
                self.assertEqual(work_pcb.read_text(), "pcb")
                self.assertTrue(self.victim.exists())
                self.assertNotIn("rollbacks", self.meta())

    def test_a_snapshot_recorded_elsewhere_is_never_looked_at(self):
        elsewhere = self.outside / self.SNAP
        elsewhere.mkdir()
        (elsewhere / "p.kicad_pcb").write_text("pcb-elsewhere")
        self.outside_before = tree_state(self.outside)
        for recorded, text in ((str(elsewhere), "snapshot not found"), (f"{UNC}\\{self.SNAP}2", "snapshot not found"),
                               ("C:", "names no usable snapshot"), ("..", "names no usable snapshot")):
            with self.subTest(recorded=recorded):
                snap = self.snapshot(None, recorded)
                (snap / "p.kicad_pcb").unlink()
                snap.rmdir()
                with never_touched(self):
                    self.assertIn(text, self.dies(self.rollback))
                self.assertEqual((self.run_dir / "work" / "p" / "p.kicad_pcb").read_text(), "pcb")
        self.snapshot(None, str(elsewhere))  # the run's own snapshot of that name is used, wherever the record points
        with redirect_stdout(Capture()), redirect_stderr(io.StringIO()):
            self.assertEqual(self.rollback(), 0)
        self.assertEqual((self.run_dir / "work" / "p" / "p.kicad_pcb").read_text(), "pcb-snap")


class FolderTest(Base):
    """Candidate and snapshot folders are always new."""

    def test_a_pre_created_candidate_id_is_skipped(self):
        planted = self.run_dir / "candidates" / "002-freerouting-run"
        (planted / "_route").mkdir(parents=True)
        (planted / "candidate.json").write_text("planted")
        (self.run_dir / "candidates" / "003-freerouting-run").write_text("a file of that name")
        run = runmod.Run(self.run_dir)
        self.assertEqual(routing._next_candidate_id(run, "freerouting", "run"), "004-freerouting-run")
        with mock.patch.object(routing, "board_facts", lambda pcb, out: {"nets": [], "tracks": [], "vias": []}), \
                mock.patch.object(routing, "_route_freerouting", lambda *a, **k: {"ok": False}):
            rec = routing.make_candidate(run, "freerouting", "run", set(), set(), argparse.Namespace())
        self.assertEqual(rec["id"], "004-freerouting-run")
        self.assertEqual((planted / "candidate.json").read_text(), "planted")
        self.assertEqual(sorted(p.name for p in (planted / "_route").iterdir()), [])
        self.assertTrue((self.run_dir / "candidates" / "004-freerouting-run" / "candidate.json").is_file())

    def test_a_pre_created_snapshot_is_not_reused(self):
        cand = self.run_dir / "candidates" / "001-c" / "project" / "p" / "p.kicad_pcb"
        cand.parent.mkdir(parents=True)
        cand.write_text("pcb-routed")
        planted = self.run_dir / "snapshots" / "001-before-001-c"
        planted.mkdir(parents=True)
        (planted / "p.kicad_pcb").write_text("planted")
        run = runmod.Run(self.run_dir)
        err = self.dies(history.accept_candidate, run, {"id": "001-c"}, "r",
                        {"cand_pcb": str(cand), "cand_pcb_sha256": sha256_file(cand)})
        self.assertIn("snapshot already exists", err)
        self.assertEqual((planted / "p.kicad_pcb").read_text(), "planted")
        self.assertEqual((self.run_dir / "work" / "p" / "p.kicad_pcb").read_text(), "pcb")


class PathTest(Base):
    """Targets, references and specs are checked before they are resolved, stat'ed or opened."""

    def start(self, target) -> str:
        return self.dies(lifecycle.cmd_start, argparse.Namespace(project=str(target), name=None, profile="default",
                                                                 new=False, with_3d=False))

    def test_a_target_below_a_junction_in_a_run_is_refused(self):
        (self.outside / "SubLib").mkdir()
        (self.outside / "SubLib" / "x.kicad_sym").write_text("(kicad_symbol_lib (version 20241209))")
        (self.outside / "q").mkdir()
        (self.outside / "q" / "q.kicad_pro").write_text("{}")
        self.outside_before = tree_state(self.outside)
        junction(self.outside, self.run_dir / "scratch" / "j")
        before = sorted(os.listdir(self.runs))
        for rel in ("SubLib", "SubLib/x.kicad_sym", "q", "q/q.kicad_pro"):
            with self.subTest(target=rel):
                self.assertIn("lies inside runs/", self.start(self.run_dir / "scratch" / "j" / rel))
        self.assertEqual(sorted(os.listdir(self.runs)), before)
        unlink_junction(self.run_dir / "scratch" / "j")

    def test_hazardous_targets_are_never_touched(self):
        for target in (f"{UNC}\\Lib", f"{UNC}\\p\\p.kicad_pro", "//kai-unc-test.invalid/share/Lib"):
            with self.subTest(target=target), never_touched(self):
                self.assertIn("UNC or device path", self.start(target))
        for target in ("C:kai-unc-test-relative", "\\kai-unc-test-rootrel\\Lib",
                       str(self.outside / "kai-unc-test.kicad_sym:stream")):
            with self.subTest(target=target), never_touched(self):
                self.assertIn("kai does not touch it", self.start(target))
        self.assertFalse(self.runs.exists() and len(os.listdir(self.runs)) > 1)

    def test_unc_sheet_and_library_references_are_listed_never_touched(self):
        proj = self.src / "p"
        (proj / "p.kicad_sch").write_text(
            '(kicad_sch\n (sheet (property "Sheetfile" "//kai-unc-test.invalid/share/s.kicad_sch"))\n'
            ' (sheet (property "Sheet file" "\\\\kai-unc-test.invalid\\share\\t.kicad_sch"))\n'
            ' (sheet (property "Sheetfile" "sub.kicad_sch")))\n')
        (proj / "sub.kicad_sch").write_text("(kicad_sch)")
        (proj / "fp-lib-table").write_text(
            '(fp_lib_table\n (lib (name "A") (uri "${KIPRJMOD}/C:kai-unc-test.pretty"))\n)\n')
        with never_touched(self):
            refs = runmod._sheet_refs(proj, proj / "p.kicad_sch", set())
            ok, refused = project._external_refs(proj, "p", self.src)
            run = types.SimpleNamespace(meta={"project_name": "p", "project_rel_dir": "p"})
            inputs = {op: check_inputs.manifest(run, op, self.src) for op in check_inputs.OPERATIONS}
            self.assertFalse(core.inside_unlinked(Path(UNC) / "s.kicad_sch", self.root))
            self.assertFalse(core.inside(Path(UNC) / "s.kicad_sch", self.root))
        unc = [str(r) for r in refs if "kai-unc-test" in str(r)]
        self.assertEqual(unc, [str(Path("//kai-unc-test.invalid/share/s.kicad_sch")), f"{UNC}\\t.kicad_sch"])
        self.assertIn(proj.resolve() / "sub.kicad_sch", refs)
        self.assertEqual(ok, [])
        self.assertEqual(sorted(r["reason"].split(":")[0] for r in refused),
                         ["a UNC or device path", "a UNC or device path", "a drive-relative path"])
        # listed as unread coverage, never as a hashed input of any check
        for op, m in inputs.items():
            self.assertFalse(any("kai-unc-test" in p for p in m["files"]), op)
            self.assertEqual(len([e for e in m["unbound"] if "kai-unc-test" in e["input"]]), 2, op)
            self.assertIn("p/sub.kicad_sch", m["files"])

    def test_a_hazardous_placement_spec_is_never_touched(self):
        for spec in (f"{UNC}\\spec.json", "C:kai-unc-test.json"):
            with self.subTest(spec=spec), never_touched(self):
                err = self.dies(edit.cmd_place, argparse.Namespace(run=str(self.run_dir), spec=spec, label="l",
                                                                   force=False))
                self.assertIn("not touched", err)
        self.assertFalse((self.run_dir / "scratch" / "edit" / "l").exists())


class SourceRootTest(Base):
    def set_root(self, value) -> None:
        meta = self.meta()
        meta["source_root"] = value
        self.write_meta(meta)

    def test_a_source_root_kai_must_not_look_at_fails_verify_source(self):
        self.assertTrue(project.verify_source(runmod.Run(self.run_dir))["source_unchanged"])  # control
        fake = self.run_dir / "scratch" / "fake"
        fake.mkdir(parents=True)
        for name in ("p.kicad_pcb", "p.kicad_pro", "p.kicad_sch"):
            (fake / "p").mkdir(exist_ok=True)
            (fake / "p" / name).write_bytes((self.src / "p" / name).read_bytes())
        junction(fake, self.outside / "fake-link")  # outside the run, leading into it
        self.outside_before = tree_state(self.outside)
        for value, text in ((str(fake), "lies inside runs/"), (str(self.outside / "fake-link"), "lies inside runs/"),
                            (UNC, "UNC or device path"), ("relative\\src", "not an absolute path"), (None, "not a path")):
            with self.subTest(source_root=value):
                self.set_root(value)
                with never_touched(self):
                    res = project.verify_source(runmod.Run(self.run_dir))
                self.assertFalse(res["source_unchanged"])
                self.assertIn(text, res["source_root_problem"])
                self.assertNotIn("added", res)
        unlink_junction(self.outside / "fake-link")
        self.outside_before = tree_state(self.outside)

    def test_a_malformed_listing_is_not_walked(self):
        (self.run_dir / "source-listing.json").write_text(json.dumps({"dirs": [str(self.outside)], "paths": []}))
        res = project.verify_source(runmod.Run(self.run_dir))
        self.assertTrue(res["source_unchanged"])
        self.assertNotIn("added", res)
        self.assertIn("malformed", res["added_note"])


if __name__ == "__main__":
    unittest.main()
