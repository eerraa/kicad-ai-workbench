"""Unit tests for kailib.project: init, report cache keys and the cache round trip (no KiCad needed)."""
import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import check_inputs, core, project  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.run import Run  # noqa: E402


def patch_runs(case, runs: Path):
    """Point every module that reads RUNS at a temp runs/ folder (Run admits only its direct children)."""
    for p in (mock.patch.object(runmod, "RUNS", runs), mock.patch.object(project, "RUNS", runs)):
        p.start()
        case.addCleanup(p.stop)


def patch_init(case, runs: Path, git_root=None):
    patch_runs(case, runs)
    for p in (mock.patch.object(project, "tool_versions", lambda: {}),
              mock.patch.object(project, "source_git_state", lambda path: None),
              mock.patch.object(project, "_git_toplevel", lambda path: git_root)):
        p.start()
        case.addCleanup(p.stop)


def junction(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class CacheTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        patch_runs(self, Path(t.name))
        self.dir = Path(t.name, "run")
        (self.dir / "work" / "p").mkdir(parents=True)
        (self.dir / "run.json").write_text(json.dumps({"project_rel_dir": "p", "project_name": "p",
                                                       "copied_dirs": ["p"], "tools": {"kicad-cli": "10.0.1"}}))
        self.sch = self.dir / "work" / "p" / "p.kicad_sch"
        self.sch.write_text("sch-1")
        self.run = Run(self.dir)

    def key(self, extra="erc"):
        return check_inputs.key(check_inputs.run_manifest(self.run, "drc"), extra)

    def test_key_stable_and_sensitive_to_every_input(self):
        k = self.key()
        self.assertEqual(self.key(), k)
        self.assertNotEqual(self.key("netlist"), k)
        self.sch.write_text("sch-2")
        k2 = self.key()
        self.assertNotEqual(k2, k)
        (self.dir / "work" / "p" / "p.kicad_pcb").write_text("pcb")  # a missing input appearing
        k3 = self.key()
        self.assertNotEqual(k3, k2)
        with mock.patch.object(check_inputs, "KICAD_CLI", self.sch):  # any other file stands for another build
            self.assertNotEqual(self.key(), k3)

    def test_project_inputs_include_subsheets_once(self):
        (self.dir / "work" / "p" / "sub").mkdir()
        (self.dir / "work" / "p" / "sub" / "s.kicad_sch").write_text("s")
        self.assertEqual(list(check_inputs.run_manifest(self.run, "netlist")["files"]),
                         ["p/p.kicad_pro", "p/p.kicad_sch", "p/sub/s.kicad_sch"])

    def test_store_cached_round_trip(self):
        self.assertIsNone(project.cached(self.run, "erc-work", "k1"))
        project.store(self.run, "erc-work", "k1", {"by_severity": {"error": 1}})
        self.assertEqual(project.cached(self.run, "erc-work", "k1"), {"by_severity": {"error": 1}})
        self.assertIsNone(project.cached(self.run, "erc-work", "k2"))
        (self.run.reports / "erc-work.json").unlink()
        self.assertIsNone(project.cached(self.run, "erc-work", "k1"))


class VerifySourceTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name)
        patch_runs(self, root / "runs")  # the source lies beside runs/, never in it (project.source_root_problem)
        self.src = root / "src"
        self.src.mkdir()
        self.files =[self.src / "p.kicad_pro", self.src / "p.kicad_sch", self.src / "p.kicad_pcb"]
        for i, f in enumerate(self.files):
            f.write_text(f"content-{i}")
        self.dir = root / "runs" / "run"
        (self.dir / "original" / "src").mkdir(parents=True)
        for f in self.files:
            shutil.copyfile(f, self.dir / "original" / "src" / f.name)
        (self.dir / "run.json").write_text(json.dumps({"project_rel_dir": "src", "project_name": "p",
                                                       "copied_dirs": ["src"], "source_root": str(root)}))
        (self.dir / "source-manifest.json").write_text(json.dumps(
            [{"rel": f"src/{f.name}", "source": str(f), "sha256": project.sha256_file(f)} for f in self.files]))
        self.run = Run(self.dir)

    def check(self):
        res = project.verify_source(self.run)
        self.assertEqual(json.loads((self.dir / "reports" / "source-check.json").read_text()), res)
        return res["source_unchanged"], res["changed"], res["missing"]

    def test_unchanged_is_ok(self):
        self.assertEqual(self.check(), (True, [], []))
        # KiCad writes a .kicad_prl beside a project it loads (ERC on original/): listed, not a change
        (self.dir / "original" / "src" / "p.kicad_prl").write_text("{}")
        res = project.verify_source(self.run)
        self.assertTrue(res["source_unchanged"])
        self.assertEqual(res["original"]["kicad_written"], ["src/p.kicad_prl"])

    def test_tampered_original_fails(self):
        orig = self.dir / "original" / "src"
        for name, change in (("changed", lambda: (orig / "p.kicad_sch").write_text("relaxed")),
                             ("added", lambda: (orig / "p.kicad_dru").write_text("(rules)")),
                             ("missing", lambda: (orig / "p.kicad_pcb").unlink())):
            with self.subTest(name=name):
                snapshot = {p.name: p.read_bytes() for p in orig.iterdir()}
                change()
                res = project.verify_source(self.run)
                self.assertEqual((res["source_unchanged"], res["source_files_unchanged"], res["original_unchanged"]),
                                 (False, True, False))
                self.assertEqual(len(res["original"][name]), 1)
                for p in orig.iterdir():
                    p.unlink()
                for n, data in snapshot.items():
                    (orig / n).write_bytes(data)
        self.assertTrue(project.verify_source(self.run)["source_unchanged"])

    def test_original_hard_link_and_kind_flip_fail(self):
        other = self.dir / "elsewhere.kicad_sch"
        os.link(self.dir / "original" / "src" / "p.kicad_sch", other)
        res = project.verify_source(self.run)
        self.assertFalse(res["source_unchanged"])
        self.assertIn("src/p.kicad_sch is a hard link", res["original"]["shared"][0])
        other.unlink()
        meta = json.loads((self.dir / "run.json").read_text())
        (self.dir / "run.json").write_text(json.dumps({**meta, "kind": "library"}))
        res = project.verify_source(Run(self.dir))
        self.assertFalse(res["source_unchanged"])
        self.assertTrue(any("original/ holds a KiCad project" in e for e in res["original"]["kind_mismatch"]))

    def test_manifest_edited_with_original_fails_against_the_source(self):
        (self.dir / "original" / "src" / "p.kicad_sch").write_text("relaxed")
        data = json.loads((self.dir / "source-manifest.json").read_text())
        data[1]["sha256"] = project.sha256_file(self.dir / "original" / "src" / "p.kicad_sch")
        (self.dir / "source-manifest.json").write_text(json.dumps(data))
        res = project.verify_source(self.run)
        self.assertEqual((res["source_unchanged"], res["original_unchanged"]), (False, True))
        self.assertEqual(res["changed"], [str(self.files[1])])

    def test_modified_file_reported(self):
        self.files[1].write_text("edited")
        self.assertEqual(self.check(), (False, [str(self.files[1])], []))

    def test_missing_file_reported(self):
        self.files[2].unlink()
        self.assertEqual(self.check(), (False, [], [str(self.files[2])]))

    def test_modified_and_missing_together(self):
        self.files[0].write_text("edited")
        self.files[2].unlink()
        self.assertEqual(self.check(), (False, [str(self.files[0])], [str(self.files[2])]))


class InitTest(unittest.TestCase):
    def test_init_copies_project_and_creates_scratch(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name)
        src = root / "src" / "p"
        src.mkdir(parents=True)
        (src / "p.kicad_pro").write_text("{}")
        (src / "p.kicad_sch").write_text("(kicad_sch)")
        (src / "p.kicad_pcb").write_text("(kicad_pcb)")
        runs = root / "runs"
        patch_init(self, runs)
        seen = {}

        def tool_versions():
            seen["active"] = core._active_run
            return {}
        with mock.patch.object(project, "tool_versions", tool_versions), \
                mock.patch.object(project, "print_json", lambda data: None):
            project.cmd_init(argparse.Namespace(project=str(src / "p.kicad_pro"), name="t", profile="default"))
        (run_dir,) = runs.iterdir()
        self.assertTrue((run_dir / "scratch").is_dir())  # documented home of experiment outputs
        self.assertEqual((run_dir / "work" / "p" / "p.kicad_sch").read_text(), "(kicad_sch)")
        self.assertEqual((run_dir / "original" / "p" / "p.kicad_pcb").read_text(), "(kicad_pcb)")
        self.assertEqual(seen["active"], run_dir)  # tool_versions' tools already keep temp files in <run>/tmp/


PCB_V = '(kicad_pcb\n\t(version {v})\n\t(generator "pcbnew")\n)\n'
SCH_V = '(kicad_sch\n\t(version {v})\n\t(generator "eeschema")\n)\n'


def fake_upgrade(writes: dict, calls: list):
    """project.run_cmd stand-in for `kicad-cli <kind> upgrade --force <file>`: resaves the file in format
    writes[kind], or fails like a file KiCad cannot load when that is None."""
    def run_cmd(cmd, **_kw):
        cmd = [str(c) for c in cmd]
        calls.append(cmd)
        kind, path = cmd[1], Path(cmd[-1])
        if writes.get(kind) is None:
            return 1, "", "Failed to load board", 0.1
        path.write_text((PCB_V if kind == "pcb" else SCH_V).format(v=writes[kind]))
        return 0, "", "", 0.1
    return run_cmd


class FileFormatTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.src = Path(t.name, "src", "p")
        self.src.mkdir(parents=True)
        (self.src / "p.kicad_pro").write_text("{}")
        self.runs = Path(t.name, "runs")
        patch_init(self, self.runs)
        p = mock.patch.object(project, "tool_versions", lambda: {"kicad_cli": "10.0.7"})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)

    def init(self, writes: dict, pcb=None, sch=None):
        """init_run on a source whose board/schematic have these format versions ("" = no version header)."""
        for kind, v, template in (("pcb", pcb, PCB_V), ("sch", sch, SCH_V)):
            if v is not None:
                (self.src / f"p.kicad_{kind}").write_text(template.format(v=v) if v else f"(kicad_{kind})")
        calls, err = [], io.StringIO()
        with mock.patch.object(project, "run_cmd", fake_upgrade(writes, calls)), mock.patch.object(sys, "stderr", err):
            run, summary = project.init_run(str(self.src / "p.kicad_pro"), "t", "default")
        self.assertEqual(summary["file_formats"], run.meta["file_formats"])
        self.assertEqual(summary["warnings"], project.format_warnings(run.meta))
        for w in summary["warnings"]:
            self.assertIn(f"kai: warning: {w}", err.getvalue())
        return run, summary, calls, err.getvalue()

    def test_older_source_warns_naming_the_installed_kicad(self):
        run, summary, calls, _ = self.init({"pcb": 20260206, "sch": 20260306}, pcb=20241229, sch=20250114)
        self.assertEqual(run.meta["file_formats"], {
            "kicad": "10.0.7",
            "pcb": {"file": "p/p.kicad_pcb", "source": 20241229, "installed": 20260206, "status": "older"},
            "sch": {"file": "p/p.kicad_sch", "source": 20250114, "installed": 20260306, "status": "older"}})
        pcb_w, sch_w = summary["warnings"]
        self.assertTrue(pcb_w.startswith("p/p.kicad_pcb is in file format 20241229, older than format 20260206 "
                                         "that KiCad 10.0.7 writes: any save in this KiCad"), pcb_w)
        self.assertIn("KiCad versions older than that format cannot open the result", pcb_w)
        self.assertIn("p/p.kicad_sch is in file format 20250114, older than format 20260306", sch_w)
        # Only throwaway copies in scratch/ were upgraded; source, original/ and work/ keep their format.
        scratch = self.runs / run.path.name / "scratch" / "format-check"
        self.assertEqual(calls, [[str(core.KICAD_CLI), k, "upgrade", "--force", str(scratch / k / f"p.kicad_{k}")]
                                 for k in ("pcb", "sch")])
        for base in (self.src, run.tree("original") / "p", run.tree("work") / "p"):
            self.assertEqual(project.format_version(base / "p.kicad_pcb"), 20241229)
            self.assertEqual(project.format_version(base / "p.kicad_sch"), 20250114)

    def test_same_version_gives_no_warning(self):
        run, summary, _, err = self.init({"pcb": 20260206, "sch": 20260306}, pcb=20260206, sch=20260306)
        self.assertEqual([run.meta["file_formats"][k]["status"] for k in ("pcb", "sch")], ["same", "same"])
        self.assertEqual(summary["warnings"], [])
        self.assertNotIn("file format", err)

    def test_newer_source_cannot_be_loaded_reliably(self):
        run, summary, _, _ = self.init({"pcb": 20260206, "sch": 20260306}, pcb=20991231, sch=20260306)
        self.assertEqual(run.meta["file_formats"]["pcb"]["status"], "newer")
        (w,) = summary["warnings"]
        self.assertTrue(w.startswith("p/p.kicad_pcb is in file format 20991231, newer than format 20260206 that "
                                     "KiCad 10.0.7 writes: this KiCad cannot load it reliably"), w)

    def test_failed_upgrade_and_missing_header_are_reported(self):
        run, summary, calls, _ = self.init({"pcb": None, "sch": 20260306}, pcb=20241229, sch="")
        pcb, sch = run.meta["file_formats"]["pcb"], run.meta["file_formats"]["sch"]
        self.assertEqual((pcb["status"], pcb["installed"]), ("unknown", None))
        self.assertEqual(pcb["error"], "kicad-cli pcb upgrade exited 1: Failed to load board")
        self.assertEqual((sch["source"], sch["status"]), (None, "unknown"))
        self.assertEqual([c[1] for c in calls], ["pcb"])  # a file without a version header is not given to KiCad
        pcb_w, sch_w = summary["warnings"]
        self.assertIn("KiCad 10.0.7 could not load p/p.kicad_pcb (file format 20241229)", pcb_w)
        self.assertIn("cannot be loaded reliably", pcb_w)
        self.assertIn("p/p.kicad_sch has no (version N) header", sch_w)

    def test_schematic_only_project(self):
        run, summary, calls, _ = self.init({"sch": 20260306}, sch=20260306)
        self.assertIsNone(run.meta["file_formats"]["pcb"])
        self.assertEqual(([c[1] for c in calls], summary["warnings"]), (["sch"], []))

    @unittest.skipUnless(core.KICAD_CLI.exists(), "kicad-cli not installed")
    def test_installed_kicad_formats_are_read_from_real_upgrades(self):
        run_dir = Path(self.runs.parent, "r")
        orig = run_dir / "original" / "p"
        orig.mkdir(parents=True)
        (orig / "p.kicad_pcb").write_text("(kicad_pcb (version 20221018) (generator pcbnew))\n")
        (orig / "p.kicad_sch").write_text('(kicad_sch (version 20230121) (generator eeschema) '
                                          '(uuid "5b1c6a3e-0000-4000-8000-000000000001") (paper "A4"))\n')
        before = {p.name: p.read_bytes() for p in orig.iterdir()}
        core.set_active_run(run_dir)  # KiCad's temp files stay in the temp run
        formats = project.file_formats(run_dir, "p", "p", "x")
        for kind, old in (("pcb", 20221018), ("sch", 20230121)):
            rec = formats[kind]
            self.assertEqual((rec["source"], rec["status"]), (old, "older"), rec)
            self.assertGreater(rec["installed"], 20240000)  # KiCad 9 and later
            copy = run_dir / "scratch" / "format-check" / kind / f"p.kicad_{kind}"
            self.assertEqual(project.format_version(copy), rec["installed"])
        self.assertEqual({p.name: p.read_bytes() for p in orig.iterdir()}, before)


class GitStateTest(unittest.TestCase):
    def test_git_queries_take_no_optional_locks_and_no_fsmonitor(self):
        calls, src = [], Path("D:/somewhere/p")
        with mock.patch.object(project, "run_cmd", lambda cmd, **kw: calls.append(cmd) or (0, "x\n", "", 0.0)):
            state = project.source_git_state(src)
            project._git_toplevel(src)
        self.assertEqual(state["commit"], "x")
        self.assertEqual(len(calls), 5)
        for cmd in calls:
            self.assertEqual(cmd[:6], ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", src])


def lib_table(path: Path, kind: str, *uris: str) -> None:
    libs = "".join(f'  (lib (name "L{i}")(type "KiCad")(uri "{u}")(options "")(descr ""))\n' for i, u in enumerate(uris))
    path.write_text(f"({kind}_lib_table (version 7)\n{libs})\n", encoding="utf-8")


class InitReferencesTest(unittest.TestCase):
    """Sheets and ${KIPRJMOD} libraries are copied only from inside the git work tree (else the project's parent)."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name).resolve()
        self.repo = self.tmp / "repo"
        self.proj = self.repo / "hardware" / "Main"
        self.libs = self.repo / "hardware" / "libraries"
        (self.libs / "fp.pretty").mkdir(parents=True)
        self.proj.mkdir()
        (self.proj / "Main.kicad_pro").write_text("{}")
        (self.proj / "Main.kicad_sch").write_text('(kicad_sch (sheet (property "Sheetfile" "../libraries/sub.kicad_sch")))')
        (self.libs / "sub.kicad_sch").write_text("(kicad_sch)")
        (self.libs / "sym.kicad_sym").write_text("(kicad_symbol_lib)")
        (self.libs / "fp.pretty" / "R.kicad_mod").write_text("(footprint)")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "notes.md").write_text("repo docs")
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        (self.outside / "big.kicad_sym").write_text("(kicad_symbol_lib)")
        self.runs = self.tmp / "runs"

    def init(self, git_root):
        patch_init(self, self.runs, git_root)
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            run, summary = project.init_run(str(self.proj / "Main.kicad_pro"), "t", "default")
        return run, summary, err.getvalue()

    def work_files(self, run):
        return sorted(p.relative_to(run.tree("work")).as_posix() for p in run.tree("work").rglob("*") if p.is_file())

    def test_repository_layout_copies_project_and_libraries(self):  # like hardware/<project> + hardware/libraries
        lib_table(self.proj / "sym-lib-table", "sym", "${KIPRJMOD}/../libraries/sym.kicad_sym")
        lib_table(self.proj / "fp-lib-table", "fp", "${KIPRJMOD}/../libraries/fp.pretty")
        run, summary, err = self.init(self.repo)
        self.assertEqual(run.meta["copied_dirs"], ["Main", "libraries"])
        others = [ln for ln in err.splitlines() if "has no (version N) header" not in ln]  # synthetic files
        self.assertEqual((run.meta["unresolved_refs"], run.meta["skipped_links"], others), ([], [], []))
        self.assertIn("libraries/fp.pretty/R.kicad_mod", self.work_files(run))
        self.assertIn("libraries/sub.kicad_sch", self.work_files(run))

    def test_references_outside_the_repository_are_recorded_not_copied(self):
        lib_table(self.proj / "sym-lib-table", "sym", "${KIPRJMOD}/../libraries/sym.kicad_sym",
                  "${KIPRJMOD}/../../../outside/big.kicad_sym")
        (self.proj / "Main.kicad_sch").write_text(
            '(kicad_sch (sheet (property "Sheetfile" "../libraries/sub.kicad_sch"))'
            '(sheet (property "Sheetfile" "../../../outside/o.kicad_sch")))')
        run, summary, err = self.init(self.repo)
        self.assertEqual(run.meta["copied_dirs"], ["Main", "libraries"])
        self.assertEqual(sorted((u["kind"], Path(u["path"])) for u in run.meta["unresolved_refs"]),
                         [("library", self.outside / "big.kicad_sym"), ("sheet", self.outside / "o.kicad_sch")])
        self.assertEqual(summary["unresolved_refs"], run.meta["unresolved_refs"])
        self.assertIn("2 reference(s) outside the allowed root were not copied", err)
        self.assertFalse(any("big.kicad_sym" in f or "outside" in f for f in self.work_files(run)))
        self.assertEqual(run.meta["allowed_root"], str(self.repo))

    def test_without_git_the_allowed_root_is_the_project_parent(self):
        lib_table(self.proj / "fp-lib-table", "fp", "${KIPRJMOD}/../libraries/fp.pretty",
                  "${KIPRJMOD}/../../docs", "${KIPRJMOD}/..")
        run, summary, _ = self.init(None)
        self.assertEqual(run.meta["copied_dirs"], ["Main", "libraries"])
        self.assertEqual(sorted(Path(u["path"]) for u in run.meta["unresolved_refs"]),
                         [self.repo / "docs", self.repo / "hardware"])  # above the parent, and the parent itself
        self.assertNotIn("docs/notes.md", self.work_files(run))

    @unittest.skipUnless(os.name == "nt", "drive letters are a Windows property")
    def test_reference_on_another_drive_is_recorded_without_crashing(self):
        drive = "Q:" if not str(self.tmp).upper().startswith("Q:") else "R:"
        (self.proj / "Main.kicad_sch").write_text(
            f'(kicad_sch (sheet (property "Sheetfile" "{drive}/elsewhere/x.kicad_sch")))')
        lib_table(self.proj / "sym-lib-table", "sym", f"${{KIPRJMOD}}/{drive}/odd.kicad_sym")
        run, summary, err = self.init(self.repo)
        self.assertEqual(run.meta["copied_dirs"], ["Main"])
        self.assertIn(("sheet", f"{drive}\\elsewhere\\x.kicad_sch"),
                      [(u["kind"], u["path"]) for u in run.meta["unresolved_refs"]])
        self.assertIn("not copied", err)

    def test_links_inside_copied_trees_are_skipped_and_recorded(self):
        junction(self.outside, self.proj / "linked")
        junction(self.outside, self.libs / "fp.pretty" / "more")
        lib_table(self.proj / "fp-lib-table", "fp", "${KIPRJMOD}/../libraries/fp.pretty")
        run, summary, err = self.init(self.repo)
        self.assertEqual(run.meta["skipped_links"], ["Main/linked", "libraries/fp.pretty/more"])
        self.assertEqual(summary["skipped_links"], run.meta["skipped_links"])
        self.assertIn("link(s)/junction(s) in the source were not followed", err)
        for target in ("original", "work"):
            self.assertFalse(os.path.lexists(run.tree(target) / "Main" / "linked"))
            self.assertFalse(os.path.lexists(run.tree(target) / "libraries" / "fp.pretty" / "more"))
        self.assertTrue((self.outside / "big.kicad_sym").exists())


class SourceWatchTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name)
        self.src = root / "src" / "p"
        (self.src / "lib").mkdir(parents=True)
        (self.src / "p.kicad_pro").write_text("{}")
        (self.src / "p.kicad_sch").write_text("(kicad_sch)")
        (self.src / "lib" / "a.kicad_sym").write_text("(sym)")
        patch_init(self, root / "runs")
        self.run, _ = project.init_run(str(self.src / "p.kicad_pro"), "t", "default")

    def test_listing_recorded_at_init(self):
        listing = json.loads((self.run.path / project.SOURCE_LISTING).read_text(encoding="utf-8"))
        self.assertEqual(listing["dirs"], ["p"])
        self.assertEqual(sorted(listing["paths"]), ["p/lib/", "p/lib/a.kicad_sym", "p/p.kicad_pro", "p/p.kicad_sch"])

    def test_added_paths_reported_kicad_artifacts_ignored(self):
        self.assertEqual(project.verify_source(self.run)["added"], [])
        (self.src / "notes.txt").write_text("agent output")
        (self.src / "build" / "deep").mkdir(parents=True)
        (self.src / "build" / "deep" / "x.kicad_pcb").write_text("copy")
        (self.src / "lib" / "b.kicad_sym").write_text("(sym)")
        (self.src / "p-backups").mkdir()
        (self.src / "p-backups" / "p.zip").write_text("z")
        for name in ("p.kicad_prl", "fp-info-cache", "~p.kicad_sch.lck", "_autosave-p.kicad_sch", "x.lck"):
            (self.src / name).write_text("k")
        res = project.verify_source(self.run)
        self.assertEqual(sorted(res["added"]), ["p/build/", "p/lib/b.kicad_sym", "p/notes.txt"])
        self.assertTrue(res["source_unchanged"])  # informational only

    def test_run_without_listing_reports_note(self):
        (self.run.path / project.SOURCE_LISTING).unlink()
        res = project.verify_source(self.run)
        self.assertNotIn("added", res)
        self.assertIn("no init-time source listing", res["added_note"])

    def test_crafted_name_stays_directly_under_runs(self):
        runs = self.run.path.parent
        for bad in ("../../x", "..\\..\\x", "C:\\evil", "..", "a/../../b"):
            with self.subTest(name=bad):
                run, _ = project.init_run(str(self.src / "p.kicad_pro"), bad, "default")
                self.assertEqual(run.path.parent, runs.resolve())
                self.assertNotIn("/", run.meta["name"])
                self.assertNotIn("\\", run.meta["name"])
        self.assertEqual(sorted(p.name for p in runs.parent.iterdir()), ["runs", "src"])
        run, _ = project.init_run(str(self.src / "p.kicad_pro"), "보드_v2", "default")  # letters of any script kept
        self.assertTrue(run.path.name.endswith("-보드_v2"))

    def test_run_folder_outside_runs_refused(self):
        with mock.patch.object(project, "inside", lambda p, r: False), \
                mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            project.init_run(str(self.src / "p.kicad_pro"), "t2", "default")

    def test_second_init_in_same_second_gets_its_own_folder(self):
        with mock.patch.object(project, "dt") as fake:
            fake.datetime.now.return_value.strftime.return_value = self.run.path.name.rsplit("-t", 1)[0]
            run2, _ = project.init_run(str(self.src / "p.kicad_pro"), "t", "default")
        self.assertEqual(run2.path.name, self.run.path.name + "-2")
        self.assertTrue((self.run.path / "original" / "p" / "p.kicad_pro").exists())


if __name__ == "__main__":
    unittest.main()
