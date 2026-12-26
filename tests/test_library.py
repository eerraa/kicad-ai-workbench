"""Library runs on synthetic libraries: start from a folder / .kicad_sym / .pretty, libcheck (load, references,
changes, formats), the library verdict, project-only command refusal and close."""
import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SCRIPTS))
from kai import cli, core, library, lifecycle, profiles, project  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.core import sha256_file  # noqa: E402

HAS_KICAD = core.KICAD_CLI.exists()
INSTALLED = {"sym": 20251024, "fp": 20260206}  # what KiCad 10.0.7 writes (only used where kicad-cli is not)


class Capture(io.StringIO):
    def reconfigure(self, **_kw):  # core.print_json reconfigures sys.stdout
        pass


def kai(*argv):
    out, err = Capture(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main([str(x) for x in argv])
        except SystemExit as exc:
            code = exc.code
    try:
        data = json.loads(out.getvalue())
    except ValueError:
        data = out.getvalue()
    return code, data, err.getvalue()


def symbol(name: str, fp: str = "", extra: str = "", value: str | None = None, extends: str | None = None) -> str:
    font = "(effects (font (size 1.27 1.27)))"
    head = f'\t\t(extends "{extends}")\n' if extends else ""  # KiCad expects it right after the name
    return (f'\t(symbol "{name}"\n{head}\t\t(exclude_from_sim no)\n\t\t(in_bom yes)\n\t\t(on_board yes)\n'
            f'\t\t(property "Reference" "R" (at 0 0 0) {font})\n'
            f'\t\t(property "Value" "{value or name}" (at 0 0 0) {font})\n'
            f'\t\t(property "Footprint" "{fp}" (at 0 0 0) {font})\n{extra}\t)\n')


def symbol_lib(*symbols: str, version: int = 20251024) -> str:
    return (f'(kicad_symbol_lib\n\t(version {version})\n\t(generator "kicad_symbol_editor")\n'
            f'\t(generator_version "10.0")\n' + "".join(symbols) + ")\n")


def esc(s: str) -> str:
    """An S-expression string body (KiCad escapes backslashes and quotes)."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def footprint(name: str, models=(), extra: str = "") -> str:
    m = "".join(f'\t(model "{esc(p)}"\n\t\t(offset (xyz 0 0 0))\n\t\t(scale (xyz 1 1 1))\n\t\t(rotate (xyz 0 0 0))\n\t)\n'
                for p in models)
    return (f'(footprint "{name}"\n\t(version 20260206)\n\t(generator "pcbnew")\n\t(generator_version "10.0")\n'
            f'\t(layer "F.Cu")\n\t(attr smd)\n{extra}{m})\n')


def junction(target: Path, link: Path) -> None:
    if os.name == "nt":  # a junction needs no symlink privilege
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def tree_state(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): (sha256_file(p), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.runs, self.archive = self.root / "runs", self.root / "archive"
        lib = self.lib = self.root / "src" / "Lib"
        (lib / "symbols").mkdir(parents=True)
        (lib / "footprints" / "TestFP.pretty").mkdir(parents=True)
        (lib / "3d").mkdir()
        (lib / "3d" / "r.step").write_text("ISO-10303-21;")
        (lib / "README.md").write_text("library\n")
        (lib / "symbols" / "Main.kicad_sym").write_text(symbol_lib(
            symbol("A", "TestFP:R_0603"), symbol("B", "Missing:X"), symbol("C", "TestFP:C_0603"),
            symbol("D", "TestFP:C_0603")), encoding="utf-8")
        (lib / "footprints" / "TestFP.pretty" / "R_0603.kicad_mod").write_text(
            footprint("R_0603", ["${KAI_TEST_LIB}/3d/r.step"]), encoding="utf-8")
        (lib / "footprints" / "TestFP.pretty" / "C_0603.kicad_mod").write_text(
            footprint("C_0603", ["${KICAD10_3DMODEL_DIR}/kai_test_missing.step"]), encoding="utf-8")
        # the user's KiCad config: a global fp-lib-table naming the source library through a variable
        cfg = self.cfg = self.root / "kicad-config"
        cfg.mkdir()
        (cfg / "kicad_common.json").write_text(json.dumps({"environment": {"vars": {"KAI_TEST_LIB": str(lib)}}}))
        (cfg / "fp-lib-table").write_text(
            '(fp_lib_table\n\t(version 7)\n'
            '\t(lib (name "TestFP") (type "KiCad") (uri "${KAI_TEST_LIB}/footprints/TestFP.pretty") (options "") '
            '(descr ""))\n'
            '\t(lib (name "Off") (type "KiCad") (uri "/nowhere/Off.pretty") (options "") (descr "") (disabled))\n)\n')
        patches = [mock.patch.object(project, "RUNS", self.runs), mock.patch.object(lifecycle, "RUNS", self.runs),
                   mock.patch.object(runmod, "RUNS", self.runs), mock.patch.object(lifecycle, "ARCHIVE", self.archive),
                   mock.patch.object(project, "tool_versions", lambda: {"kicad_cli": "10.0.7"}),
                   mock.patch.object(project, "source_git_state", lambda path: None),
                   mock.patch.object(library, "USER_CONFIG", cfg)]
        if not HAS_KICAD:
            patches.append(mock.patch.object(library, "installed_formats", lambda run_dir: dict(INSTALLED)))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)
        self.before = tree_state(self.root / "src")

    def tearDown(self):
        self.assertEqual(tree_state(self.root / "src"), self.before, "the source library was written")

    def start(self, target, *extra) -> dict:
        code, ctx, err = kai("start", target, "--profile", "default", *extra)
        self.assertEqual(code, 0, err)
        return ctx


class StartTest(Base):
    def test_folder_target_creates_then_resumes(self):
        ctx = self.start(self.lib, "--name", "lib")
        self.assertEqual((ctx["action"], ctx["kind"], ctx["gate"]), ("created", "library", None))
        run = Path(ctx["run"])
        meta = json.loads((run / "run.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["kind"], meta["copied_dirs"], meta["source_library"], meta["models_copied"]),
                         ("library", ["Lib"], str(self.lib), False))
        totals = meta["inventory"]["totals"]
        self.assertEqual(totals, {"symbol_libraries": 1, "symbols": 4, "footprint_libraries": 1, "footprints": 2})
        self.assertEqual(meta["inventory"]["symbol_libraries"][0]["version"], 20251024)
        self.assertEqual(meta["inventory"]["footprint_libraries"][0]["versions"], [20260206])
        self.assertEqual(meta["inventory"]["models"], {"files": 1, "bytes": 13, "copied": False})
        self.assertTrue(any("3D model file(s)" in n for n in ctx["notes"]))
        self.assertTrue((run / "work/Lib/symbols/Main.kicad_sym").is_file())
        self.assertFalse((run / "work/Lib/3d/r.step").exists())  # 3D models stay in the source by default
        self.assertFalse(os.stat(run / "original/Lib/symbols/Main.kicad_sym").st_mode & stat.S_IWRITE)
        self.assertEqual(ctx["next_step"]["command"], f"kai libcheck {run.name}")
        self.assertEqual(ctx["file_formats"]["installed"]["sym"], 20251024)
        self.assertEqual(ctx["warnings"], [])

        again = self.start(self.lib)
        self.assertEqual((again["action"], again["run"]), ("resumed", str(run)))
        upper = str(self.lib).upper()
        if os.name == "nt" or Path(upper).exists():
            self.assertEqual(self.start(upper)["run"], str(run))
        else:
            self.assertEqual(kai("start", upper)[0], 2)
            self.assertEqual(self.start(self.lib)["run"], str(run))
        new = self.start(self.lib, "--new", "--with-3d")
        self.assertNotEqual(new["run"], str(run))
        self.assertTrue((Path(new["run"]) / "work/Lib/3d/r.step").is_file())
        self.assertEqual([o["path"] for o in new["other_runs"]], [str(run)])

    def test_single_symbol_file_and_single_pretty(self):
        ctx = self.start(self.lib / "symbols" / "Main.kicad_sym")
        run = Path(ctx["run"])
        self.assertEqual(json.loads((run / "run.json").read_text(encoding="utf-8"))["copied_dirs"],
                         ["Main.kicad_sym"])
        self.assertTrue((run / "work/Main.kicad_sym").is_file())
        self.assertEqual(ctx["inventory"]["totals"]["symbols"], 4)

        ctx = self.start(self.lib / "footprints" / "TestFP.pretty")
        run = Path(ctx["run"])
        self.assertEqual(sorted(p.name for p in (run / "work/TestFP.pretty").iterdir()),
                         ["C_0603.kicad_mod", "R_0603.kicad_mod"])
        self.assertEqual(ctx["inventory"]["totals"]["footprints"], 2)
        empty = self.root / "empty"
        empty.mkdir()
        self.assertIsNone(library.library_target(str(empty)))  # no libraries: not a library target

    def test_project_folder_is_not_a_library(self):
        (self.lib / "Lib.kicad_pro").write_text("{}")
        try:
            self.assertIsNone(library.library_target(str(self.lib)))
        finally:
            (self.lib / "Lib.kicad_pro").unlink()
            self.before = tree_state(self.root / "src")

    def test_list_and_status_show_the_kind(self):
        run = Path(self.start(self.lib)["run"])
        code, out, _ = kai("list")
        entry = next(e for e in out["runs"] if e["name"] == run.name)
        self.assertEqual((entry["kind"], entry["source_library"], entry["source_exists"], entry["gate"]),
                         ("library", str(self.lib), True, None))
        code, out, _ = kai("status", run.name)
        self.assertEqual((code, out["kind"], out["inventory"]["footprints"]), (0, "library", 2))


class RefusalTest(Base):
    def test_project_only_commands_refuse_library_runs(self):
        run = Path(self.start(self.lib)["run"]).name
        for argv in (["erc", run], ["netlist", run], ["drc", run], ["context", run], ["pins", run, "U1"],
                     ["datasheets", run], ["happy", run], ["review-merge", run], ["diff", run], ["classify", run],
                     ["gate", run, "--status", "PASS", "--reason", "x"], ["route", run], ["compare", run],
                     ["inefficiency", run], ["optimize", run, "--nets", "A"], ["accept", run, "c", "--reason", "x"],
                     ["rollback", run], ["place", run, "l", "--spec", "s.json"], ["edit", run, "l", "--check"],
                     ["cli", run, "--", "version"], ["export", run, "bom"], ["report", run],
                     ["bench-prep", run], ["facts", run], ["refine", run, "c"], ["reevaluate", run, "c"]):
            with self.subTest(cmd=argv[0]):
                code, _out, err = kai(*argv)
                self.assertEqual(code, 2)
                self.assertIn("is a library run", err)
                self.assertIn("kai libcheck", err)

    def test_libcheck_refuses_a_project_run(self):
        src = self.root / "proj" / "p"
        src.mkdir(parents=True)
        (src / "p.kicad_pro").write_text("{}")
        with mock.patch.object(project, "_git_toplevel", lambda path: None):
            run = Path(self.start(src / "p.kicad_pro")["run"])
        code, _out, err = kai("libcheck", run.name)
        self.assertEqual(code, 2)
        self.assertIn("project run", err)


@unittest.skipUnless(HAS_KICAD, "kicad-cli not installed")
class LibcheckTest(Base):
    def setUp(self):
        super().setUp()
        self.run = Path(self.start(self.lib, "--name", "lib")["run"])
        self.work = self.run / "work" / "Lib"

    def libcheck(self):
        code, out, err = kai("libcheck", self.run.name)
        return code, json.loads((self.run / "reports" / "libcheck.json").read_text(encoding="utf-8")), out

    def test_unchanged_library_is_clean_with_pre_existing_problems(self):
        code, r, _ = self.libcheck()
        self.assertEqual(code, 0)
        self.assertTrue(r["clean"])
        self.assertTrue(r["load"]["ran"])
        self.assertEqual([lib["loads"] for lib in r["load"]["libraries"]], [True, True])
        refs = r["references"]
        self.assertEqual(refs["new_unresolved"], 0)
        pre = {(u["item"], u["ref"]) for u in refs["unresolved"]}
        self.assertEqual(pre, {("Lib/symbols/Main.kicad_sym:B", "Missing:X"),
                               ("Lib/footprints/TestFP.pretty/C_0603.kicad_mod",
                                "${KICAD10_3DMODEL_DIR}/kai_test_missing.step")})
        self.assertTrue(all(u["pre_existing"] for u in refs["unresolved"]))
        self.assertEqual(refs["resolved"], 4)  # A, C, D footprints and the R_0603 model (from the source)
        self.assertEqual(refs["variables"]["KAI_TEST_LIB"]["from"],
                         f"KiCad settings {self.cfg / 'kicad_common.json'} (environment.vars)")
        self.assertIn("KiCad default", refs["variables"]["KICAD10_3DMODEL_DIR"]["from"])
        self.assertEqual(r["changes"]["symbols"], [])
        self.assertEqual(r["changes"]["footprints"], [])
        self.assertTrue((self.run / "reports" / "libcheck.md").is_file())
        self.assertFalse((self.run / "scratch" / "libcheck").exists())  # scratch copies removed

        code, final, _ = kai("final", self.run.name)
        self.assertEqual((code, final["verdict"]["status"]), (0, "PASS"))
        self.assertEqual(len([n for n in final["verdict"]["notes"] if n.startswith("pre-existing")]), 2)
        code, ctx, _ = kai("start", self.lib)
        self.assertIn(f"kai close {self.run.name} --status done", ctx["next_step"]["command"])

    def test_new_unresolved_references_and_changes_fail_the_verdict(self):
        fp = self.work / "footprints" / "TestFP.pretty"
        (fp / "R_0603.kicad_mod").unlink()  # still in the source: the global table is redirected to work/
        (fp / "C_0603.kicad_mod").write_text(footprint("C_0603", ["${KICAD10_3DMODEL_DIR}/kai_test_missing.step",
                                                                  "${KAI_UNDEFINED_VAR}/x.step"]), encoding="utf-8")
        (fp / "N.kicad_mod").write_text(footprint("N", ["kicad-embed://n.step"]), encoding="utf-8")
        (self.work / "symbols" / "Main.kicad_sym").write_text(symbol_lib(
            symbol("A", "TestFP:R_0603"), symbol("B", "Missing:X", value="B2"), symbol("D", "TestFP:C_0603"),
            symbol("E", "TestFP:N"), symbol("F", "NoColon"),
            symbol("G", extends="Nope")), encoding="utf-8")
        (self.work / "README.md").write_text("changed\n")
        code, r, out = self.libcheck()
        self.assertEqual(code, 1)
        self.assertFalse(r["clean"])
        self.assertEqual([(f["library"], f["failing_symbols"], f["pre_existing"]) for f in r["load"]["failed"]],
                         [("Lib/symbols/Main.kicad_sym", ["G"], False)])
        new = {(u["kind"], u["item"], u["ref"]) for u in r["references"]["unresolved"] if not u["pre_existing"]}
        self.assertEqual(new, {
            ("footprint", "Lib/symbols/Main.kicad_sym:A", "TestFP:R_0603"),
            ("footprint", "Lib/symbols/Main.kicad_sym:F", "NoColon"),
            ("extends", "Lib/symbols/Main.kicad_sym:G", "Nope"),
            ("model", "Lib/footprints/TestFP.pretty/C_0603.kicad_mod", "${KAI_UNDEFINED_VAR}/x.step"),
            ("model", "Lib/footprints/TestFP.pretty/N.kicad_mod", "kicad-embed://n.step")})
        pre = {(u["item"], u["ref"]) for u in r["references"]["unresolved"] if u["pre_existing"]}
        self.assertEqual(pre, {("Lib/symbols/Main.kicad_sym:B", "Missing:X"),
                               ("Lib/footprints/TestFP.pretty/C_0603.kicad_mod",
                                "${KICAD10_3DMODEL_DIR}/kai_test_missing.step")})
        self.assertEqual(r["references"]["undefined_variables"], {"KAI_UNDEFINED_VAR": 1})
        a = next(u for u in r["references"]["unresolved"] if u["item"].endswith(":A"))
        self.assertIn("has no footprint R_0603", a["reason"])
        self.assertIn("global table", a["reason"])
        ch = r["changes"]
        self.assertEqual(ch["symbols"], [{"library": "Lib/symbols/Main.kicad_sym", "status": "changed",
                                          "added": ["E", "F", "G"], "removed": ["C"], "changed": ["B"]}])
        self.assertEqual(ch["footprints"], [{"library": "Lib/footprints/TestFP.pretty", "status": "changed",
                                             "added": ["N"], "removed": ["R_0603"], "changed": ["C_0603"]}])
        self.assertEqual(ch["other_files"], {"added": [], "removed": [], "changed": ["Lib/README.md"]})

        code, final, _ = kai("final", self.run.name)
        self.assertEqual((code, final["verdict"]["status"]), (1, "FAIL"))
        self.assertIn("new unresolved footprint reference: Lib/symbols/Main.kicad_sym:A -> TestFP:R_0603: "
                      f"TestFP from the global table {self.cfg / 'fp-lib-table'} "
                      f"({self.work / 'footprints' / 'TestFP.pretty'}) has no footprint R_0603",
                      final["verdict"]["reasons"])
        # KiCad refuses a library whose derived symbol lacks its parent; the search names the symbol
        self.assertEqual(final["verdict"]["reasons"][0],
                         "work library does not load in KiCad 10.0.7: Lib/symbols/Main.kicad_sym (G)")
        self.assertEqual(len(final["verdict"]["reasons"]), 6, final["verdict"]["reasons"])
        self.assertTrue(final["source_unchanged"])

    def test_load_failures_are_detected_and_narrowed(self):
        lib = self.work / "symbols" / "Main.kicad_sym"
        text = lib.read_text(encoding="utf-8")
        lib.write_text(text.replace('\t(symbol "C"', symbol("Bad", extra="\t\t(bogus_token 1)\n") + '\t(symbol "C"'),
                       encoding="utf-8")
        (self.work / "footprints" / "TestFP.pretty" / "W.kicad_mod").write_text(
            footprint("W", extra="\t(wat 1)\n"), encoding="utf-8")
        (self.work / "symbols" / "Cut.kicad_sym").write_text(symbol_lib(symbol("X"))[:-3], encoding="utf-8")
        code, r, _ = self.libcheck()
        self.assertEqual(code, 1)
        failed = {f["library"]: f for f in r["load"]["failed"]}
        self.assertEqual(set(failed), {"Lib/symbols/Main.kicad_sym", "Lib/symbols/Cut.kicad_sym",
                                       "Lib/footprints/TestFP.pretty"})
        self.assertEqual(failed["Lib/symbols/Main.kicad_sym"]["failing_symbols"], ["Bad"])
        self.assertFalse(failed["Lib/symbols/Main.kicad_sym"]["pre_existing"])
        self.assertEqual(failed["Lib/footprints/TestFP.pretty"]["failing_footprints"], ["W"])
        self.assertIn("never closed", failed["Lib/symbols/Cut.kicad_sym"]["parse_hint"])
        self.assertNotIn("pre_existing", failed["Lib/symbols/Cut.kicad_sym"])  # not in the original
        self.assertIn("exited", failed["Lib/symbols/Main.kicad_sym"]["error"])
        code, final, _ = kai("final", self.run.name)
        self.assertEqual(code, 1)
        self.assertEqual(sum(x.startswith("work library does not load") for x in final["verdict"]["reasons"]), 3)

    def test_pre_existing_load_failure_is_marked(self):
        src = self.root / "src2" / "Broken.pretty"
        src.mkdir(parents=True)
        (src / "W.kicad_mod").write_text(footprint("W", extra="\t(wat 1)\n"), encoding="utf-8")
        (src / "OK.kicad_mod").write_text(footprint("OK"), encoding="utf-8")
        run = Path(self.start(src)["run"])
        code, _out, _ = kai("libcheck", run.name)
        r = json.loads((run / "reports" / "libcheck.json").read_text(encoding="utf-8"))
        self.assertEqual(code, 1)
        self.assertEqual([(f["library"], f["failing_footprints"], f["pre_existing"]) for f in r["load"]["failed"]],
                         [("Broken.pretty", ["W"], True)])

    def test_older_source_format_warns(self):
        src = self.root / "src3" / "Old.kicad_sym"
        src.parent.mkdir(parents=True)
        src.write_text(symbol_lib(symbol("R"), version=20211014), encoding="utf-8")
        code, ctx, err = kai("start", src, "--profile", "default")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(ctx["warnings"]), 1)
        self.assertTrue(ctx["warnings"][0].startswith("symbol library Old.kicad_sym is in file format 20211014, "
                                                      "older than format 20251024 that KiCad 10.0.7 writes"))
        self.assertIn("older than that format cannot open the result", ctx["warnings"][0])
        self.assertIn(ctx["warnings"][0], err)
        run = Path(ctx["run"])
        code, _out, _ = kai("libcheck", run.name)
        r = json.loads((run / "reports" / "libcheck.json").read_text(encoding="utf-8"))
        self.assertEqual(r["warnings"], ctx["warnings"])
        code, final, _ = kai("final", run.name)
        self.assertEqual(code, 0)
        self.assertIn(ctx["warnings"][0], final["verdict"]["notes"])

    def test_close_packages_and_verifies(self):
        (self.work / "symbols" / "Main.kicad_sym").write_text(symbol_lib(symbol("A", "TestFP:R_0603")),
                                                             encoding="utf-8")
        self.assertEqual(kai("libcheck", self.run.name)[0], 0)
        code, out, err = kai("close", self.run.name, "--status", "done")
        self.assertEqual(code, 0, err)
        dest = Path(out["archive"])
        self.assertFalse(self.run.exists())
        for rel in ("library/Lib/symbols/Main.kicad_sym", "library/Lib/footprints/TestFP.pretty/R_0603.kicad_mod",
                    "library/Lib/README.md", "records/run.json", "records/reports/libcheck.json",
                    "records/reports/libcheck.md", "changes.json", "close.json"):
            self.assertTrue((dest / rel).is_file(), rel)
        self.assertFalse((dest / "project").exists())
        rec = json.loads((dest / "close.json").read_text(encoding="utf-8"))
        self.assertEqual((rec["kind"], rec["source_library"]), ("library", str(self.lib)))
        for rel, digest in rec["files"].items():
            self.assertEqual(sha256_file(dest / rel), digest, rel)
        changes = json.loads((dest / "changes.json").read_text(encoding="utf-8"))
        self.assertEqual(changes["changed"], ["Lib/symbols/Main.kicad_sym"])

    def test_tampered_original_fails_final(self):
        # an agent that edits original/ can make a new problem look pre-existing; final must still fail
        bad = symbol_lib(symbol("A", "TestFP:R_0603"), symbol("B", "Missing:X"), symbol("C", "TestFP:C_0603"),
                         symbol("D", "TestFP:C_0603"), symbol("F", "Gone:F"))
        orig = self.run / "original" / "Lib" / "symbols" / "Main.kicad_sym"
        os.chmod(orig, stat.S_IREAD | stat.S_IWRITE)
        orig.write_text(bad, encoding="utf-8")
        (self.work / "symbols" / "Main.kicad_sym").write_text(bad, encoding="utf-8")
        code, r, _ = self.libcheck()
        self.assertEqual(code, 0)  # F looks pre-existing against the tampered baseline
        code, final, _ = kai("final", self.run.name)
        self.assertEqual((code, final["verdict"]["status"], final["source_unchanged"]), (1, "FAIL", False))
        self.assertTrue(any("original/ (the baseline of pre-existing vs new) no longer matches" in x
                            for x in final["verdict"]["reasons"]), final["verdict"]["reasons"])
        code, src, _ = kai("verify-source", self.run.name)
        self.assertEqual((code, src["source_files_unchanged"], src["original"]["changed"]),
                         (1, True, ["Lib/symbols/Main.kicad_sym"]))

    def test_reference_paths_are_contained_and_foreign_variables_stay_out(self):
        fp = self.work / "footprints" / "TestFP.pretty"
        unsafe = ["//kai-unc-test.invalid/share/m.step", "\\\\kai-unc-test.invalid\\share\\m.step",
                  "\\\\?\\C:\\kai-unc-test\\m.step", "C:\\kai-unc-test\\m.step:stream"]
        if os.name == "nt":
            unsafe += ["C:kai-unc-test.step", "\\kai-unc-test\\m.step"]
        (fp / "U.kicad_mod").write_text(footprint("U", unsafe + ["${KAI_SECRET_TEST}/m.step"]), encoding="utf-8")
        (self.work / "symbols" / "Main.kicad_sym").write_text(symbol_lib(
            symbol("A", "TestFP:R_0603"), symbol("E1", "TestFP:../../symbols/Main"), symbol("E2", "TestFP:C:/x"),
            symbol("E3", "TestFP:.."), symbol("U", "TestFP:U")), encoding="utf-8")
        seen: list = []

        def spy(fn):
            def wrapper(p, *a, **k):
                seen.append(str(p))
                return fn(p, *a, **k)
            return wrapper

        spies = [mock.patch.object(os, n, spy(getattr(os, n))) for n in ("stat", "lstat", "open", "scandir")] + \
                [mock.patch.object(os.path, n, spy(getattr(os.path, n)))
                 for n in ("realpath", "isfile", "isdir", "exists", "lexists")]
        with mock.patch.dict(os.environ, {"KAI_SECRET_TEST": "C:\\kai-secret-value"}), contextlib.ExitStack() as stack:
            for s in spies:
                stack.enter_context(s)
            code, r, _ = self.libcheck()
        self.assertEqual([s for s in seen if "kai-unc-test" in s], [])
        refs = r["references"]
        status = {u["ref"]: u for u in refs["unchecked"] if u["item"].endswith("U.kicad_mod")}
        self.assertEqual(set(status), set(unsafe) | {"${KAI_SECRET_TEST}/m.step"})
        self.assertIn("not KiCad path variables", status["${KAI_SECRET_TEST}/m.step"]["reason"])
        self.assertEqual(refs["not_expanded_variables"], ["KAI_SECRET_TEST"])
        escapes = {u["ref"]: u["reason"] for u in refs["unresolved"] if u["item"].split(":")[-1] in ("E1", "E2", "E3")}
        self.assertEqual(set(escapes), {"TestFP:../../symbols/Main", "TestFP:C:/x", "TestFP:.."})
        self.assertTrue(all("not a plain name" in why for why in escapes.values()))
        text = "".join((self.run / "reports" / n).read_text(encoding="utf-8") for n in ("libcheck.json", "libcheck.md"))
        self.assertNotIn("kai-secret-value", text)
        self.assertNotIn("kai-secret-value", json.dumps(kai("final", self.run.name)[1]))

    def test_nested_table_in_the_source_is_read_from_the_run_copy(self):
        nested = '(fp_lib_table\n\t(version 7)\n)\n'
        (self.lib / "nested-fp-lib-table").write_text(nested)
        self.before = tree_state(self.root / "src")
        (self.cfg / "fp-lib-table").write_text(
            '(fp_lib_table\n\t(version 7)\n\t(lib (name "Nest") (type "Table") '
            '(uri "${KAI_TEST_LIB}/nested-fp-lib-table") (options "") (descr ""))\n)\n')
        run = Path(self.start(self.lib, "--new")["run"])
        (run / "work" / "Lib" / "nested-fp-lib-table").write_text(
            '(fp_lib_table\n\t(version 7)\n\t(lib (name "NestFP") (type "KiCad") '
            '(uri "${KAI_TEST_LIB}/footprints/TestFP.pretty") (options "") (descr ""))\n)\n')
        (run / "work" / "Lib" / "symbols" / "Main.kicad_sym").write_text(symbol_lib(symbol("A", "NestFP:R_0603")),
                                                                        encoding="utf-8")
        scope = library.Scope(runmod.Run(run), "work")
        got = scope.footprint("NestFP:R_0603")
        self.assertEqual(got["status"], "resolved", got)
        self.assertEqual(got["path"], str(run / "work" / "Lib" / "footprints" / "TestFP.pretty" / "R_0603.kicad_mod"))
        self.assertIn("> Nest", got["via"])

    def test_malformed_fields_give_findings_not_errors(self):
        (self.work / "fp-lib-table").write_text(
            '(fp_lib_table\n\t(version 7)\n\t(lib (name (x)) (type "KiCad") (uri "/x"))\n'
            '\t(lib ((name)) (type "KiCad"))\n)\n')
        (self.work / "footprints" / "TestFP.pretty" / "M.kicad_mod").write_text(
            footprint("M", extra="\t(embedded_files (file (name (x))))\n"), encoding="utf-8")
        (self.work / "symbols" / "Main.kicad_sym").write_text(symbol_lib(
            symbol("A", "TestFP:R_0603"), symbol("G2", extra="\t\t(extends (x))\n")), encoding="utf-8")
        code, r, _ = self.libcheck()
        self.assertIn(code, (0, 1))
        self.assertTrue(any(u["reason"] == "malformed extends form: no parent name" for u in r["references"]["unresolved"]))
        table = next(t for t in r["references"]["lib_tables"] if t["table"].startswith("run table"))
        self.assertEqual(len(table["rows_skipped"]), 2)

    def test_narrowing_keeps_derived_symbols_with_their_parents(self):
        lib = self.work / "symbols" / "Main.kicad_sym"
        lib.write_text(symbol_lib(symbol("P"), symbol("C", extends="P"), symbol("D", extends="P"),
                                  symbol("Bad", extra="\t\t(bogus_token 1)\n")), encoding="utf-8")
        code, r, _ = self.libcheck()
        self.assertEqual(code, 1)
        failed = {f["library"]: f for f in r["load"]["failed"]}
        self.assertEqual(failed["Lib/symbols/Main.kicad_sym"]["failing_symbols"], ["Bad"])
        lib.write_text(symbol_lib(symbol("P"), symbol("Q")).replace('\t(generator "kicad_symbol_editor")',
                                                                     '\t(bogus 1)\n\t(generator "kicad_symbol_editor")'),
                       encoding="utf-8")
        code, r, _ = self.libcheck()
        f = next(f for f in r["load"]["failed"] if f["library"] == "Lib/symbols/Main.kicad_sym")
        self.assertNotIn("failing_symbols", f)
        self.assertIn("every symbol removed", f["library_wide"])
        code, final, _ = kai("final", self.run.name)
        self.assertIn("work library does not load in KiCad 10.0.7: Lib/symbols/Main.kicad_sym (library-wide)",
                      final["verdict"]["reasons"])


class CloseMismatchTest(Base):
    def test_hash_mismatch_keeps_the_run(self):
        run = Path(self.start(self.lib)["run"])
        real = lifecycle._copy_file

        def corrupt(src, dst):
            real(src, dst)
            if str(dst).endswith(".kicad_sym"):
                Path(dst).write_text("tampered")

        with mock.patch.object(lifecycle, "_copy_file", corrupt):
            code, out, _ = kai("close", run.name, "--status", "abandoned")
        self.assertEqual(code, 1)
        self.assertTrue(run.is_dir())
        self.assertIn("hash mismatch: library/Lib/symbols/Main.kicad_sym", out["errors"])


class BoundaryTest(Base):
    """Nothing outside the run is written, locked or deleted through a link planted in the run."""

    def setUp(self):
        super().setUp()
        self.run = Path(self.start(self.lib)["run"])
        self.outside = self.root / "outside"
        (self.outside / "libcheck").mkdir(parents=True)
        (self.outside / "libcheck" / "keep.txt").write_text("outside")
        self.outside_before = tree_state(self.outside)

    def tearDown(self):
        super().tearDown()
        self.assertEqual(tree_state(self.outside), self.outside_before, "a file outside the run changed")

    def refused(self, text: str, cmd: str = "libcheck") -> None:
        code, _out, err = kai(cmd, self.run.name, *(["--status", "done"] if cmd == "close" else []))
        self.assertEqual(code, 2, err)
        self.assertIn(text, err)

    def test_lock_file_hard_linked_to_a_source_file_is_refused(self):
        lock = self.run / lifecycle.LOCK_NAME
        if lock.exists():
            lock.unlink()
        os.link(self.lib / "symbols" / "Main.kicad_sym", lock)
        self.refused(".kai-lock is a hard link")
        self.refused(".kai-lock is a hard link", "close")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):  # the lock itself refuses it too
            lifecycle.acquire_lock(self.run, "kai test")
        self.assertIn("does not open it", lifecycle.read_lock(self.run)["note"])
        lock.unlink()  # tearDown: the source file's content and mtime are unchanged

    def test_junction_at_a_run_folder_is_refused(self):
        for name in ("scratch", "reports", "tmp"):
            with self.subTest(folder=name):
                d = self.run / name
                if d.exists():
                    d.rename(self.run / f"{name}.bak")
                junction(self.outside, d)
                self.refused(f"{name}/ is a link or junction")
                self.refused(f"{name}/ is a link or junction", "close")
                os.rmdir(d) if os.name == "nt" else os.unlink(d)
                if (self.run / f"{name}.bak").exists():
                    (self.run / f"{name}.bak").rename(d)

    def test_links_at_run_files_are_refused(self):
        for name in ("journal.jsonl", "profile-notes.md", "source-manifest.json", "run.json"):
            with self.subTest(file=name):
                target = self.run / name
                copy = self.outside / name
                shutil.copyfile(target, copy)
                target.unlink()
                os.link(copy, target)
                self.refused(f"{name} is a hard link")
                target.unlink()
                shutil.copyfile(copy, target)
                copy.unlink()

    def test_loader_deletes_only_below_the_run(self):
        run = runmod.Run(self.run)
        shutil.rmtree(self.run / "scratch")
        junction(self.outside, self.run / "scratch")  # planted after the run was checked
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            library._Loader(run)
        self.assertIn("leads through a link or junction", err.getvalue())
        os.rmdir(self.run / "scratch") if os.name == "nt" else os.unlink(self.run / "scratch")
        (self.run / "scratch").mkdir()
        junction(self.outside / "libcheck", self.run / "scratch" / "libcheck")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            library._Loader(run)

    def test_reference_through_a_junction_in_the_run_is_not_followed(self):
        (self.outside / "x.step").write_text("x")
        self.outside_before = tree_state(self.outside)
        run = runmod.Run(self.run)
        junction(self.outside, self.run / "work" / "Lib" / "jlink")  # after the check (the tree scan refuses it)
        self.refused("work/Lib/jlink is a link or junction")
        scope = library.Scope(run, "work")
        got = scope.model("${KAI_TEST_LIB}/jlink/x.step", set())  # the source path, redirected into work/
        self.assertEqual(got["status"], "unchecked", got)
        self.assertIn("link or junction: not followed", got["reason"])

    @unittest.skipUnless(HAS_KICAD, "kicad-cli not installed")
    def test_reports_hard_links_are_replaced_not_written_through(self):
        (self.run / "reports").mkdir(exist_ok=True)
        run = runmod.Run(self.run)
        for name in ("libcheck.md", "libcheck.json"):
            os.link(self.outside / "libcheck" / "keep.txt", self.run / "reports" / name)
        self.refused("reports/libcheck.json is a hard link")  # the tree scan refuses the run as it is
        with mock.patch.object(runmod.Run, "resolve", lambda ref: run):  # planted after the check
            self.assertEqual(kai("libcheck", self.run.name)[0], 0)
        self.assertTrue((self.run / "reports" / "libcheck.md").read_text(encoding="utf-8").startswith("# Library"))
        self.assertEqual(os.stat(self.run / "reports" / "libcheck.json").st_nlink, 1)


class TargetTest(Base):
    """Targets kai must not copy are refused before any run folder exists."""

    def assert_refused(self, target, text: str, *extra) -> None:
        before = sorted(os.listdir(self.runs)) if self.runs.exists() else []
        code, _out, err = kai("start", target, "--profile", "default", *extra)
        self.assertEqual(code, 2, err)
        self.assertIn(text, err)
        self.assertEqual(sorted(os.listdir(self.runs)) if self.runs.exists() else [], before)

    def test_links_runs_and_the_workbench_are_refused(self):
        junction(self.lib, self.root / "linked")
        self.assert_refused(self.root / "linked", "is a link or junction")
        run = Path(self.start(self.lib)["run"])
        junction(self.lib, run / "scratch" / "linked_lib")
        self.assert_refused(run / "scratch" / "linked_lib", "is a link or junction")
        shutil.copytree(self.lib, run / "scratch" / "copied_lib")
        self.assert_refused(run / "scratch" / "copied_lib", "lies inside runs/")
        self.assert_refused(run, "lies inside runs/")
        self.assert_refused(self.runs, "holds runs/")
        self.assert_refused(self.root, "holds runs/")
        self.assert_refused(core.WORKBENCH, "holds the workbench")
        self.assert_refused(core.WORKBENCH.parent, "holds the workbench")
        self.assert_refused(core.WORKBENCH / "tests", "lies inside the workbench")
        self.assert_refused(core.WORKBENCH / "tests" / "x.kicad_pro", "lies inside the workbench")

    def test_archive_may_seed_a_run_the_data_root_may_not(self):
        with mock.patch.object(project, "DATA_ROOT", self.root), mock.patch.object(project, "ARCHIVE", self.archive):
            self.assert_refused(self.lib, "lies inside the data root")
            closed = self.archive / "20260101-000000-lib" / "library" / "Lib"
            shutil.copytree(self.lib, closed)
            self.assertEqual(self.start(closed)["kind"], "library")

    def test_library_folder_holding_a_project_is_refused(self):
        repo = self.root / "repo"
        (repo / "libs" / "X.pretty").mkdir(parents=True)
        (repo / "libs" / "X.pretty" / "R.kicad_mod").write_text(footprint("R"), encoding="utf-8")
        (repo / "board").mkdir()
        (repo / "board" / "b.kicad_pro").write_text("{}")
        self.assert_refused(repo, "also holds KiCad project(s)")

    def test_empty_targets_and_unknown_profiles_leave_no_run(self):
        empty = self.root / "e" / "E.pretty"
        empty.mkdir(parents=True)
        self.assert_refused(empty, "no KiCad library to copy")
        (empty / "m.step").write_text("x")  # 3D models only
        self.assert_refused(empty, "no KiCad library to copy")
        self.assert_refused(self.root / "e", "no KiCad library to copy")  # holds an (empty) .pretty folder
        (self.root / "none").mkdir()
        self.assert_refused(self.root / "none", "found 0")  # no library and no project
        code, _out, err = kai("start", self.lib, "--profile", "no-such-profile")
        self.assertEqual(code, 2)
        self.assertIn("profile not found", err)
        self.assertFalse(self.runs.exists() and os.listdir(self.runs))
        with mock.patch.object(profiles, "SETTINGS", {"style": {"angle": 30}}):  # a broken machine default style
            code, _out, err = kai("start", self.lib)
        self.assertEqual(code, 2)
        self.assertIn("kai.settings.json: style must be", err)
        self.assertFalse(self.runs.exists() and os.listdir(self.runs))


class CloseCompletenessTest(Base):
    def test_library_run_without_its_libraries_is_not_closed(self):
        run = Path(self.start(self.lib)["run"])
        shutil.rmtree(run / "work" / "Lib")
        code, out, _err = kai("close", run.name, "--status", "done")
        self.assertEqual(code, 1)
        self.assertTrue((run / "run.json").is_file())
        self.assertTrue(any("holds no symbol or footprint library" in e for e in out["errors"]), out["errors"])
        self.assertTrue(any("work/Lib is missing" in e for e in out["errors"]), out["errors"])

    def test_kind_flipped_in_run_json_is_not_closed(self):
        src = self.root / "proj" / "p"
        src.mkdir(parents=True)
        (src / "p.kicad_pro").write_text("{}")
        with mock.patch.object(project, "_git_toplevel", lambda path: None):
            run = Path(self.start(src / "p.kicad_pro")["run"])
        meta = json.loads((run / "run.json").read_text(encoding="utf-8"))
        (run / "run.json").write_text(json.dumps({**meta, "kind": "library"}), encoding="utf-8")
        code, out, _err = kai("close", run.name, "--status", "done")
        self.assertEqual(code, 1)
        self.assertTrue(any("original/ holds a KiCad project" in e for e in out["errors"]), out["errors"])
        self.assertTrue((run / "run.json").is_file())


class ClosingStatusTest(Base):
    def test_status_after_an_interrupted_close_points_to_close(self):
        run = Path(self.start(self.lib)["run"])
        meta = json.loads((run / "run.json").read_text(encoding="utf-8"))
        meta["closing"] = {"archive": str(self.archive / run.name), "status": "done", "at": "x"}
        (run / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        code, out, _err = kai("status", run.name)
        self.assertEqual(code, 0)
        self.assertTrue(out["next_step"]["command"].startswith(f"kai close {run.name} --status done"),
                        out["next_step"])


def board_with_model(model: str) -> str:
    return ('(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")\n'
            ' (general (thickness 1.6)) (paper "A4")\n'
            ' (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\n (setup (pad_to_mask_clearance 0))\n'
            ' (net 0 "")\n (footprint "T:R" (layer "F.Cu") (uuid "11111111-1111-1111-1111-111111111111") (at 10 10)\n'
            '  (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS") (uuid "11111111-1111-1111-1111-111111111112")'
            ' (effects (font (size 1 1))))\n  (attr smd)\n'
            f'  (model "{model}" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0))))\n'
            ' (gr_rect (start 0 0) (end 20 20) (stroke (width 0.1) (type solid)) (fill no) (layer "Edge.Cuts")'
            ' (uuid "11111111-1111-1111-1111-111111111113"))\n)\n')


@unittest.skipUnless(HAS_KICAD, "kicad-cli not installed")
class VariableTest(Base):
    """kai resolves KiCad's variables the way kicad-cli 10 does (pcb export step reports 'File not found' for a
    model it cannot resolve), and expands no other environment variable."""
    MODEL = "Resistor_SMD.3dshapes/R_0603_1608Metric.step"

    def kicad_finds(self, model: str) -> bool:
        d = Path(tempfile.mkdtemp(dir=self.root))
        (d / "b.kicad_pcb").write_text(board_with_model(model), encoding="utf-8")
        _rc, so, se, _ = core.run_cmd([core.KICAD_CLI, "pcb", "export", "step", "-o", d / "o.step",
                                       d / "b.kicad_pcb"], timeout=300)
        return "File not found" not in so + se  # a found file that is no model fails later, differently

    def test_versioned_fallbacks_match_kicad(self):
        stock = library.KICAD_SHARE / "3dmodels" / self.MODEL
        if not stock.is_file():
            self.skipTest("KiCad's stock 3D models are not installed")
        third = self.root / "third"
        third.mkdir()
        shutil.copyfile(stock, third / "x.step")
        n = library.MAJOR
        cases = {f"${{KICAD{n}_3DMODEL_DIR}}/{self.MODEL}": True, f"${{KICAD9_3DMODEL_DIR}}/{self.MODEL}": True,
                 f"${{KICAD6_3DMODEL_DIR}}/{self.MODEL}": True, f"${{KISYS3DMOD}}/{self.MODEL}": True,
                 f"${{KICAD9_FOOTPRINT_DIR}}/../3dmodels/{self.MODEL}": True,
                 f"${{KICAD9_SYMBOL_DIR}}/../3dmodels/{self.MODEL}": True,
                 f"${{KICAD{n}_3RD_PARTY}}/x.step": True, "${KICAD9_3RD_PARTY}/x.step": True,
                 f"${{KICAD9_TEMPLATE_DIR}}/../3dmodels/{self.MODEL}": False,
                 f"${{KAI_UNDEFINED_TEST_VAR}}/{self.MODEL}": False}
        with mock.patch.dict(os.environ, {f"KICAD{n}_3RD_PARTY": str(third)}):
            scope = library.Scope(runmod.Run(Path(self.start(self.lib)["run"])), "work")
            for raw, expected in cases.items():
                with self.subTest(model=raw):
                    got = scope.model(raw, set())
                    self.assertEqual(got["status"] == "resolved", expected, got)
                    self.assertEqual(self.kicad_finds(raw), expected)
        self.assertIn("fallback for KICAD9_3DMODEL_DIR", scope.used["KICAD9_3DMODEL_DIR"]["from"])
        self.assertIn("process environment", scope.used["KICAD9_3RD_PARTY"]["from"])

    def test_third_party_default_matches_kicad(self):
        default = library.third_party_default()
        sample = next((p for p in default.rglob("*") if p.is_file()), None) if default.is_dir() else None
        if sample is None or f"KICAD{library.MAJOR}_3RD_PARTY" in os.environ:
            self.skipTest("no file in KiCad's default 3rd-party folder to compare with")
        raw = f"${{KICAD{library.MAJOR}_3RD_PARTY}}/{sample.relative_to(default).as_posix()}"
        scope = library.Scope(runmod.Run(Path(self.start(self.lib)["run"])), "work")
        self.assertEqual(scope.model(raw, set())["status"], "resolved")
        self.assertTrue(self.kicad_finds(raw))

    def test_fallback_table_row_resolves(self):
        (self.cfg / "fp-lib-table").write_text(
            '(fp_lib_table\n\t(version 7)\n\t(lib (name "Res9") (type "KiCad") '
            '(uri "${KICAD9_FOOTPRINT_DIR}/Resistor_SMD.pretty") (options "") (descr ""))\n)\n')
        if not (library.KICAD_SHARE / "footprints" / "Resistor_SMD.pretty" / "R_0603_1608Metric.kicad_mod").is_file():
            self.skipTest("KiCad's stock footprints are not installed")
        scope = library.Scope(runmod.Run(Path(self.start(self.lib)["run"])), "work")
        self.assertEqual(scope.footprint("Res9:R_0603_1608Metric")["status"], "resolved")


class LayoutTest(unittest.TestCase):
    def test_library_run_needs_no_project_fields(self):
        with tempfile.TemporaryDirectory() as t:
            run = Path(t) / "r"
            (run / "work" / "Lib").mkdir(parents=True)
            self.assertEqual(runmod.layout_errors(run, {"kind": "library", "copied_dirs": ["Lib"]}), [])
            self.assertEqual(runmod.layout_errors(run, {"kind": "library", "copied_dirs": ["X.kicad_sym"]}), [])
            self.assertTrue(runmod.layout_errors(run, {"kind": "library", "copied_dirs": ["../x"]}))
            self.assertTrue(runmod.layout_errors(run, {"kind": "board", "copied_dirs": ["Lib"]}))
            self.assertTrue(runmod.layout_errors(run, {"copied_dirs": ["Lib"]}))  # a project run needs its fields


class SexprTest(unittest.TestCase):
    def test_parse_and_errors(self):
        root, spans = library.parse_sexpr('(a (b "x \\"y\\"") (c 1))\ntrailing')
        self.assertEqual(root, ["a", ["b", 'x "y"'], ["c", "1"]])
        self.assertEqual(spans, [(3, 16), (17, 22)])
        for text, msg in (("(a\n(b)", "line 1: '(' opened here is never closed"), ("(a)\n)", None),
                          (")", "line 1: unmatched ')'"), ('(a\n"open', "line 2: unterminated string"),
                          ("", "empty file")):
            with self.subTest(text=text):
                if msg is None:
                    self.assertEqual(library.parse_sexpr(text)[0], ["a"])
                else:
                    with self.assertRaises(library.SexprError) as cm:
                        library.parse_sexpr(text)
                    self.assertIn(msg, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
