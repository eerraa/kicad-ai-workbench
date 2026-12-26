"""Unit tests for kailib.run.Run on synthetic run folders (no KiCad needed)."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import core  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.run import Run  # noqa: E402


def make_run(path, **meta):
    (path / "work" / "p").mkdir(parents=True)
    (path / "run.json").write_text(json.dumps({"project_rel_dir": "p", "project_name": "p", "copied_dirs": ["p"],
                                               **meta}))
    return path


def junction(target: Path, link: Path) -> None:
    """A directory link that needs no symlink privilege on Windows."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class InsideUnlinkedStreamTest(unittest.TestCase):
    """core.inside_unlinked answers False, never raises, for alternate data streams and OS errors."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name) / "run"
        (self.root / "scratch").mkdir(parents=True)
        (self.root / "scratch" / "f.txt").write_text("x")
        self.outside = Path(t.name) / "outside"
        self.outside.mkdir()

    def test_stream_under_junction_is_false_not_an_error(self):
        j = self.root / "scratch" / "j"
        junction(self.outside, j)
        for p in (Path(f"{j}:stream"), Path(f"{j}:stream:$DATA"), j / "x:stream"):
            with self.subTest(path=str(p)):
                self.assertFalse(core.inside_unlinked(p, self.root))

    def test_stream_under_plain_folder_is_false(self):
        f = self.root / "scratch" / "f.txt"
        self.assertTrue(core.inside_unlinked(f, self.root))  # the plain file itself still counts
        for p in (Path(f"{f}:stream"), Path(f"{f}::$DATA"), Path(f"{self.root / 'scratch'}:s") / "new.txt"):
            with self.subTest(path=str(p)):
                self.assertFalse(core.inside_unlinked(p, self.root))

    def test_any_os_error_is_false(self):
        for exc in (NotADirectoryError(267, "The directory name is invalid"), PermissionError(5, "denied"),
                    OSError(123, "bad name")):
            with self.subTest(exc=type(exc).__name__), mock.patch.object(core.os.path, "realpath", side_effect=exc):
                self.assertFalse(core.inside_unlinked(self.root / "scratch" / "f.txt", self.root))


class WriteThroughTest(unittest.TestCase):
    """core writers never write through a link or hard link planted at the target name."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.victim = self.root / "victim.txt"
        self.victim.write_text("victim")

    def test_write_text_and_json_replace_a_hard_link(self):
        for writer, name in ((lambda p: core.write_text(p, "new"), "a.md"), (lambda p: core.write_json(p, {"a": 1}),
                                                                            "a.json")):
            with self.subTest(name=name):
                target = self.root / name
                os.link(self.victim, target)
                writer(target)
                self.assertEqual(self.victim.read_text(), "victim")
                self.assertEqual(os.stat(target).st_nlink, 1)
                self.assertEqual(os.stat(self.victim).st_nlink, 1)
        self.assertEqual(json.loads((self.root / "a.json").read_text()), {"a": 1})
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["a.json", "a.md", "victim.txt"])  # no temp

    def test_append_text_refuses_a_hard_link(self):
        target = self.root / "journal.jsonl"
        core.append_text(target, "one\n")
        core.append_text(target, "two\n")
        self.assertEqual(target.read_text(), "one\ntwo\n")
        with mock.patch.object(core.os, "write", lambda fd, data: len(data) - 1), self.assertRaises(OSError):
            core.append_text(target, "cut\n")  # a full disk is no success
        target.unlink()
        os.link(self.victim, target)
        with self.assertRaises(OSError):
            core.append_text(target, "x\n")
        self.assertEqual(self.victim.read_text(), "victim")

    def test_entry_problem_and_path_hazard(self):
        self.assertIsNone(core.entry_problem(self.root / "missing"))
        self.assertIsNone(core.entry_problem(self.victim))
        self.assertIsNone(core.entry_problem(self.root, folder=True))
        self.assertEqual(core.entry_problem(self.root), "is not a regular file")
        junction(self.root, self.root / "j")
        self.assertEqual(core.entry_problem(self.root / "j", folder=True), "is a link or junction")
        os.rmdir(self.root / "j") if os.name == "nt" else os.unlink(self.root / "j")
        for s, hazard in (("//srv/share/m.step", "UNC"), ("\\\\srv\\share\\m.step", "UNC"),
                          ("\\\\?\\C:\\x.step", "UNC or device"), ("\\\\.\\pipe\\x", "UNC or device"),
                          ("C:\\x.step:s", "stream"), ("C:/x.step", None if os.name == "nt" else "invalid path"),
                          ("rel/x.step", None)):
            with self.subTest(path=s):
                got = core.path_hazard(s)
                self.assertTrue(got is None if hazard is None else hazard in got, got)
        self.assertIn("drive-relative", core.path_hazard("C:x.step"))
        self.assertIn("root-relative", core.path_hazard("\\x.step"))


class RunTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.runs = Path(t.name, "runs")
        self.alpha = make_run(self.runs / "20260101-000000-alpha")
        make_run(self.runs / "20260101-000001-beta")
        p = mock.patch.object(runmod, "RUNS", self.runs)  # read by Run.resolve
        p.start()
        self.addCleanup(p.stop)

    def assert_dies(self, fn, *args):
        with mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit):
            fn(*args)

    def test_resolve_by_path_and_unique_fragment(self):
        self.assertEqual(Run.resolve(str(self.alpha)).path, self.alpha.resolve())
        self.assertEqual(Run.resolve("alpha").path, self.alpha.resolve())
        self.assertEqual(Run.resolve("alpha").meta["project_name"], "p")

    def test_resolve_ambiguous_missing_and_non_run(self):
        self.assert_dies(Run.resolve, "2026")
        self.assert_dies(Run.resolve, "gamma")
        (self.runs / "not-a-run").mkdir()
        self.assert_dies(Run.resolve, "not-a-run")

    def test_only_real_folders_directly_under_runs(self):
        outside = make_run(self.runs.parent / "elsewhere")
        self.assert_dies(Run, outside)
        self.assert_dies(Run, make_run(self.alpha / "nested"))
        records = make_run(self.runs.parent / "archive" / "x" / "records")  # an archive's records/ has a run.json
        self.assert_dies(Run, records)
        self.assert_dies(Run.resolve, str(records))
        link = self.runs / "20260101-000002-linked"
        junction(outside, link)  # a junction inside runs/ to a run folder elsewhere
        self.assertTrue((link / "run.json").exists())
        self.assert_dies(Run, link)
        self.assert_dies(Run.resolve, "linked")
        self.assert_dies(Run.resolve, str(link))

    def refused(self, run_dir, **meta) -> str:
        """stderr of Run(run_dir) after run.json got `meta` (None removes a key); it must refuse."""
        data = json.loads((run_dir / "run.json").read_text())
        for k, v in meta.items():
            data.pop(k) if v is None else data.__setitem__(k, v)
        (run_dir / "run.json").write_text(json.dumps(data))
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err), self.assertRaises(SystemExit) as cm:
            Run(run_dir)
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("refused, its run.json is unusable", err.getvalue())
        return err.getvalue()

    def test_tampered_layout_fields_are_refused(self):
        r = make_run(self.runs / "20260101-000003-layout", copied_dirs=["p", "libs"])
        (r / "original" / "p").mkdir(parents=True)
        Run(r)  # the valid layout is accepted
        valid = {"copied_dirs": ["p", "libs"], "project_rel_dir": "p", "project_name": "p"}
        bad_rels = ["..", "../x", "p/../../x", "./p", "p/", "/p", "\\p", "C:\\x", "C:x", "C:/x", "\\\\srv\\share",
                    "", 5, None, ["p"]]
        for rel in bad_rels:
            with self.subTest(copied_dirs_entry=rel):
                self.assertIn("copied_dirs entry is not a relative path",
                              self.refused(r, **{**valid, "copied_dirs": ["p", rel]}))
            with self.subTest(project_rel_dir=rel):
                self.assertIn("project_rel_dir is not a relative path",
                              self.refused(r, **{**valid, "project_rel_dir": rel}))
        for dirs in ([], "p", None, {"p": 1}):
            with self.subTest(copied_dirs=dirs):
                self.assertIn("copied_dirs is not a non-empty list", self.refused(r, **{**valid, "copied_dirs": dirs}))
        for name in ("../p", "a/b", "a\\b", "", ".", "..", "C:p", 7, None):
            with self.subTest(project_name=name):
                self.assertIn("project_name is not a plain file name",
                              self.refused(r, **{**valid, "project_name": name}))

    def test_links_on_the_way_are_refused(self):
        def unlink_dir_link(p):
            os.rmdir(p) if os.name == "nt" else os.unlink(p)  # removes the junction/symlink, not its target

        outside = self.runs.parent / "outside"
        (outside / "p").mkdir(parents=True)
        r = make_run(self.runs / "20260101-000004-links", copied_dirs=["p", "lib"])
        (r / "original").mkdir()
        Run(r)  # work/lib absent: checked by name
        junction(outside, r / "work" / "lib")  # a copied dir that leads out of work/
        self.assertIn("copied_dirs entry 'lib' does not lie inside work/", self.refused(r))
        unlink_dir_link(r / "work" / "lib")
        junction(outside / "p", r / "original" / "p")  # the project folder of original/ leads out
        self.assertIn("project_rel_dir 'p' does not lie inside original/", self.refused(r))
        unlink_dir_link(r / "original" / "p")
        (r / "work" / "p").rmdir()
        junction(outside / "p", r / "work" / "p")
        self.assertIn("project file 'p/p.kicad_pro' does not lie inside work/", self.refused(r))
        unlink_dir_link(r / "work" / "p")
        (r / "work" / "p").mkdir()
        (outside / "p" / "p.kicad_pro").write_text("{}")
        os.link(outside / "p" / "p.kicad_pro", r / "work" / "p" / "p.kicad_pro")  # shares its file with outside
        self.assertIn("work/p/p.kicad_pro is a hard link shared with 1 other name(s)", self.refused(r))
        (r / "work" / "p" / "p.kicad_pro").unlink()
        Run(r)
        moved = self.runs.parent / "moved-work"
        (r / "work").rename(moved)
        junction(moved, r / "work")  # work/ itself a junction
        self.assertIn("work/ is a link or junction", self.refused(r))
        unlink_dir_link(r / "work")
        Run(r)  # work/ gone (an interrupted close): checked by name only, still closeable

    def test_links_at_folders_and_files_kai_writes_are_refused(self):
        outside = self.runs.parent / "outside"
        outside.mkdir()
        r = self.alpha
        for name in runmod.RUN_DIRS:
            with self.subTest(folder=name):
                junction(outside, r / name)
                self.assertIn(f"{name}/ is a link or junction", self.refused(r))
                os.rmdir(r / name) if os.name == "nt" else os.unlink(r / name)
        for name in runmod.RUN_FILES:
            with self.subTest(file=name):
                target = r / name
                saved = target.read_bytes() if target.exists() else None
                copy = outside / name
                copy.write_bytes(saved if saved is not None else b"{}")
                if saved is not None:
                    target.unlink()
                os.link(copy, target)
                self.assertIn(f"{name} is a hard link shared with 1 other name(s)", self.refused(r))
                target.unlink()
                if saved is not None:
                    target.write_bytes(json.dumps(json.loads(saved)).encode() if name == "run.json" else saved)
        self.assertEqual(sorted(p.name for p in outside.iterdir()), sorted(runmod.RUN_FILES))
        Run(r)  # plain entries again

    def test_project_files(self):
        pf = Run(self.alpha).project_files("original")
        self.assertEqual(pf["pcb"], self.alpha.resolve() / "original" / "p" / "p.kicad_pcb")
        self.assertEqual(pf["dir"], self.alpha.resolve() / "original" / "p")

    def test_journal_appends_records(self):
        run = Run(self.alpha)
        run.journal("one", n=1)
        run.journal("two", text="한글")
        lines = (self.alpha / "journal.jsonl").read_text(encoding="utf-8").splitlines()
        recs = [json.loads(ln) for ln in lines]
        self.assertEqual([(r["event"], r.get("n"), r.get("text")) for r in recs], [("one", 1, None), ("two", None, "한글")])
        self.assertTrue(all("at" in r for r in recs))

    def test_every_journal_line_is_read_whatever_stands_beside_it(self):
        """A text may hold a character that str.splitlines() ends a line at, and a crash may cut a line anywhere."""
        run, journal = Run(self.alpha), self.alpha / "journal.jsonl"
        texts = ["a\u2028b", "a\u2029b", "a\x85b"]
        for text in texts:
            run.journal("said", text=text)
        self.assertEqual([e["text"] for e in runmod.read_journal(self.alpha) if e["event"] == "said"], texts)
        for cut in (5, 1):  # inside the JSON and inside a character of the text
            with self.subTest(cut=cut):
                journal.unlink()
                run.journal("one", text="kept")
                run.journal("two", text="\ud55c\uae00")
                raw = journal.read_bytes()
                journal.write_bytes(raw[:raw.index("\uae00".encode()) + (cut if cut == 1 else -cut)])
                run.journal("three", text="after")
                self.assertEqual([e["event"] for e in runmod.read_journal(self.alpha)], ["one", "three"])

    def test_record_and_detect_unjournaled_pcb_change(self):
        run = Run(self.alpha)
        run.record_work_pcb()  # no PCB yet: nothing recorded
        self.assertNotIn("work_pcb_sha256", json.loads((self.alpha / "run.json").read_text()))
        self.assertFalse(run.work_pcb_unjournaled())
        pcb = self.alpha / "work" / "p" / "p.kicad_pcb"
        pcb.write_text("pcb-1")
        self.assertFalse(run.work_pcb_unjournaled())  # no known hash
        run.record_work_pcb()
        self.assertIn("work_pcb_sha256", json.loads((self.alpha / "run.json").read_text()))
        self.assertFalse(Run(self.alpha).work_pcb_unjournaled())
        pcb.write_text("pcb-2")
        self.assertTrue(Run(self.alpha).work_pcb_unjournaled())

    def test_gate_banner(self):
        run = Run(self.alpha)
        self.assertIn("SCHEMATIC GATE = UNSET", run.gate_banner())
        run.meta["gate"] = {"status": "BLOCKED"}
        self.assertIn("SCHEMATIC GATE = BLOCKED", run.gate_banner())
        self.assertIn("UNVERIFIED EXPERIMENT", run.gate_banner())
        # Unbound legacy PASS is LEGACY_UNBOUND -> still emits UNVERIFIED EXPERIMENT banner.
        run.meta["gate"] = {"status": "PASS"}
        self.assertIn("SCHEMATIC GATE = LEGACY_UNBOUND", run.gate_banner())
        # Properly hash-bound PASS with all required evidence files suppresses the banner.
        from kai import export as exportmod
        (self.alpha / "work" / "p" / "p.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")
        (self.alpha / "work" / "p" / "p.kicad_pro").write_text("{}", encoding="utf-8")
        core.write_json(self.alpha / "reports" / "erc-work.json", {"by_severity": {}})
        core.write_json(self.alpha / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        core.write_json(self.alpha / "reports" / "deep-review-summary.json", {"verified": 0, "quarantined": []})
        run.meta["gate"] = {"status": "PASS", "reason": "ok", "bound": exportmod.gate_binding(run)}
        self.assertIsNone(run.gate_banner())


def sheet(path, *children):
    path.parent.mkdir(parents=True, exist_ok=True)
    props = "".join(f'\n  (sheet (property "Sheetname" "{c}")\n    (property  "Sheetfile" "{c}"))' for c in children)
    path.write_text(f"(kicad_sch (version 20250114){props}\n)\n", encoding="utf-8")


class ProjectRefsTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.proj = Path(t.name, "proj").resolve()
        self.proj.mkdir()

    def test_lib_table_refs_only_project_relative_entries(self):
        (self.proj / "sym-lib-table").write_text(
            '(sym_lib_table (version 7)\n'
            '  (lib (name "Local")(type "KiCad")(uri "${KIPRJMOD}/lib/local.kicad_sym")(options "")(descr ""))\n'
            '  (lib (name "Std")(type "KiCad")(uri "${KICAD9_SYMBOL_DIR}/Device.kicad_sym")(options "")(descr ""))\n'
            ')\n', encoding="utf-8")
        (self.proj / "fp-lib-table").write_text(
            '(fp_lib_table (version 7)\n'
            '  (lib (name "Fp")(type "KiCad")(uri "${KIPRJMOD}/fp/my.pretty")(options "")(descr ""))\n'
            '  (lib (name "Abs")(type "KiCad")(uri "C:/libs/abs.pretty")(options "")(descr ""))\n'
            ')\n', encoding="utf-8")
        self.assertEqual(runmod._lib_table_refs(self.proj),
                         [self.proj / "lib" / "local.kicad_sym", self.proj / "fp" / "my.pretty"])

    def test_lib_table_refs_resolves_parent_paths_and_missing_tables(self):
        self.assertEqual(runmod._lib_table_refs(self.proj), [])
        (self.proj / "fp-lib-table").write_text(
            '(fp_lib_table (lib (name "Up")(type "KiCad")(uri "${KIPRJMOD}/../shared/up.pretty")))', encoding="utf-8")
        self.assertEqual(runmod._lib_table_refs(self.proj), [self.proj.parent / "shared" / "up.pretty"])

    def test_sheet_refs_nested_in_depth_first_order(self):
        root = self.proj / "p.kicad_sch"
        sheet(root, "a.kicad_sch", "sub/b.kicad_sch")
        sheet(self.proj / "a.kicad_sch", "a1.kicad_sch")
        sheet(self.proj / "a1.kicad_sch")
        sheet(self.proj / "sub" / "b.kicad_sch", "c.kicad_sch")  # relative to the sheet that references it
        sheet(self.proj / "sub" / "c.kicad_sch")
        self.assertEqual(runmod._sheet_refs(self.proj, root, set()),
                         [self.proj / "a.kicad_sch", self.proj / "a1.kicad_sch", self.proj / "sub" / "b.kicad_sch",
                          self.proj / "sub" / "c.kicad_sch"])

    def test_sheet_refs_read_kicad6_sheet_file_fields(self):
        root = self.proj / "p.kicad_sch"
        root.write_text('(kicad_sch (version 20211123)\n  (sheet (property "Sheet name" "Amp" (id 0) (at 0 0 0))\n'
                        '    (property "Sheet file" "amp.kicad_sch" (id 1) (at 0 2 0)))\n)\n', encoding="utf-8")
        sheet(self.proj / "amp.kicad_sch", "deep.kicad_sch")
        self.assertEqual(runmod._sheet_refs(self.proj, root, set()),
                         [self.proj / "amp.kicad_sch", self.proj / "deep.kicad_sch"])

    def test_sheet_refs_seen_guard_stops_repeats_and_cycles(self):
        root = self.proj / "p.kicad_sch"
        sheet(root, "a.kicad_sch", "a.kicad_sch", "missing.kicad_sch")
        sheet(self.proj / "a.kicad_sch", "p.kicad_sch")  # cycle back to the root
        seen = set()
        refs = runmod._sheet_refs(self.proj, root, seen)
        a, p = self.proj / "a.kicad_sch", self.proj / "p.kicad_sch"
        self.assertEqual(refs, [a, p, a, self.proj / "missing.kicad_sch"])  # each file is expanded once
        self.assertEqual(seen, {root, a})
        self.assertEqual(runmod._sheet_refs(self.proj, root, seen), [])  # already seen

    def test_sheet_refs_outside_root_listed_not_opened(self):
        root = self.proj / "p.kicad_sch"
        sheet(root, "../outside/o.kicad_sch")
        sheet(self.proj.parent / "outside" / "o.kicad_sch", "deeper.kicad_sch")
        outside = self.proj.parent / "outside" / "o.kicad_sch"
        self.assertEqual(runmod._sheet_refs(self.proj, root, set(), self.proj), [outside])
        self.assertEqual(runmod._sheet_refs(self.proj, root, set()),  # without a root: followed
                         [outside, self.proj.parent / "outside" / "deeper.kicad_sch"])


class WalkTest(unittest.TestCase):
    def test_links_and_junctions_are_skipped_and_recorded(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name).resolve()
        (root / "outside").mkdir()
        (root / "outside" / "secret.txt").write_text("s")
        src = root / "src"
        (src / "sub").mkdir(parents=True)
        (src / "a.kicad_sch").write_text("a")
        (src / "sub" / "b.kicad_sym").write_text("b")
        (src / "_autosave-a.kicad_sch").write_text("x")
        junction(root / "outside", src / "sub" / "j")
        skipped = []
        files = sorted(p.relative_to(src).as_posix() for p in runmod._iter_tree(src, skipped=skipped))
        self.assertEqual(files, ["a.kicad_sch", "sub/b.kicad_sym"])
        self.assertEqual(skipped, [src / "sub" / "j"])
        dst = root / "dst"
        runmod._copy_tree(src, dst)
        self.assertFalse((dst / "sub" / "j").exists())
        skipped = []
        self.assertEqual(list(runmod._walk(src / "sub" / "j", skipped)), [])  # the start itself may be a link
        self.assertEqual(skipped, [src / "sub" / "j"])
        self.assertEqual(list(runmod._walk(root / "missing")), [])


if __name__ == "__main__":
    unittest.main()
