"""kai cli: allowed kicad-cli subcommands, argument and path rules (inputs below work/ or scratch/, new outputs
below scratch/ only, no link, junction, hard link, stream or device name, no option smuggled in a value),
journaling, kicad-cli's exit code and the entry points. Refusals write nothing anywhere."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from kai import cli, core, kicli, lifecycle, project  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.run import Run  # noqa: E402

DEMOS = core.KICAD_BIN.parent / "share" / "kicad" / "demos"
DEMO = DEMOS / "complex_hierarchy"
KICAD = core.KICAD_CLI.is_file() and DEMO.is_dir()
PWSH = shutil.which("pwsh")


class Capture(io.StringIO):
    def reconfigure(self, **_kw):  # kai reconfigures sys.stdout
        pass


def kai(*argv):
    """(exit code, parsed stdout JSON or text, stderr) of cli.main."""
    out, err = Capture(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main([str(x) for x in argv])
        except SystemExit as exc:
            code = exc.code
    text = out.getvalue()
    try:
        data = json.loads(text)
    except ValueError:
        data = text
    return code, data, err.getvalue()


def junction(target: Path, link: Path) -> None:
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


def snapshot(root: Path) -> dict:
    """Every file, link and folder under root (links and junctions not followed) with size and mtime."""
    out = {}

    def walk(d):
        for e in os.scandir(d):
            link = core.is_link(e.path)
            if e.is_dir(follow_symlinks=False) and not link:
                out[e.path] = "dir"
                walk(e.path)
            else:
                st = os.lstat(e.path)
                out[e.path] = (st.st_size, st.st_mtime_ns, link)
    walk(root)
    return out


def journal(run_dir: Path) -> list[dict]:
    return [json.loads(ln) for ln in (run_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()]


class RunBase(unittest.TestCase):
    """A temp workbench (runs/ patched) with runs of a synthetic project or of copies of a KiCad demo."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.runs = self.root / "runs"
        for p in (mock.patch.object(project, "RUNS", self.runs), mock.patch.object(lifecycle, "RUNS", self.runs),
                  mock.patch.object(runmod, "RUNS", self.runs),
                  mock.patch.object(lifecycle, "ARCHIVE", self.root / "archive"),
                  mock.patch.object(project, "tool_versions", lambda: {}),
                  mock.patch.object(project, "source_git_state", lambda path: None),
                  mock.patch.object(project, "_git_toplevel", lambda path: None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)
        self.outside = self.root / "outside"
        self.outside.mkdir()

    def synthetic_run(self) -> Path:
        src = self.root / "src" / "p"
        src.mkdir(parents=True)
        (src / "p.kicad_pro").write_text("{}")
        (src / "p.kicad_sch").write_text("(kicad_sch)")
        (src / "p.kicad_pcb").write_text("(kicad_pcb)")
        return self.start(src / "p.kicad_pro")

    def demo_run(self, name="t", edit=None) -> Path:
        """A run of a copy of the demo; `edit(pcb_text) -> pcb_text` changes the copy's board first."""
        src = self.root / f"src-{name}" / DEMO.name
        shutil.copytree(DEMO, src)
        if edit:
            pcb = src / f"{DEMO.name}.kicad_pcb"
            pcb.write_text(edit(pcb.read_text(encoding="utf-8")), encoding="utf-8")
        return self.start(src / f"{DEMO.name}.kicad_pro", name)

    def start(self, pro: Path, name="t") -> Path:
        code, ctx, err = kai("start", pro, "--new", "--name", name, "--profile", "default")
        self.assertEqual(code, 0, err)
        run_dir = Path(ctx["run"]).resolve()  # as Run sees it
        self.work = run_dir / "work" / pro.parent.name
        return run_dir


class RefusalTest(RunBase):
    def setUp(self):
        super().setUp()
        self.run_dir = self.synthetic_run()
        self.scratch = self.run_dir / "scratch"
        sealed = self.run_dir / "exports" / "old"
        sealed.mkdir(parents=True)
        (sealed / "manifest.json").write_text("{}")
        self.checked = Run.resolve(str(self.run_dir))  # the run as resolve checked it, before any link is planted

    def assert_refused(self, args, expect: str, dashdash=True, scan: str | None = None):
        """kicli refuses `args`, writing nothing. With `scan`, a link or hard link is planted in the run: the tree
        scan refuses the run at resolve first (naming `scan`), and kicli's own check is then exercised on the run
        as resolve checked it before the link was planted (a link planted while the command runs)."""
        argv = ["cli", self.run_dir, *(["--"] if dashdash else []), *args]
        before = snapshot(self.root)
        if scan:
            code, _data, err = kai(*argv)
            self.assertEqual(code, 2, err)
            self.assertIn(scan, err)
            self.assertEqual(snapshot(self.root), before, "a refused call wrote something")
        with mock.patch.object(Run, "resolve", lambda ref: self.checked) if scan else contextlib.nullcontext():
            code, _data, err = kai(*argv)
        self.assertEqual(code, 2, err)
        self.assertIn("refused (nothing was run)", err)
        self.assertIn(expect, err)
        self.assertEqual(snapshot(self.root), before, "a refused call wrote something")

    def test_disallowed_subcommands(self):
        for args in (["sch", "upgrade", "p.kicad_sch"], ["pcb", "upgrade", "p.kicad_pcb"],
                     ["jobset", "run", "--file", "x.kicad_jobset", "p.kicad_pro"], ["fp", "upgrade", "x.pretty"],
                     ["sym", "upgrade", "x.kicad_sym"], ["pcb", "import", "x.brd"], ["sch", "export"],
                     ["--version"]):
            with self.subTest(args=args):
                self.assert_refused(args, "kai edit")
                self.assert_refused(args, "kai edit", dashdash=False)
        self.assert_refused([], "no kicad-cli arguments")
        self.assert_refused(["pcb", "drc", "--refill-zones", "--save-board", "-o", "../../scratch/d.rpt",
                             "p.kicad_pcb"], "saves the input board")

    def test_outputs_only_below_scratch(self):
        pos = ["pcb", "export", "pos"]
        self.assert_refused([*pos, "p.kicad_pcb"], "needs -o/--output")
        for out in ("pos.csv", "../../original/p/pos.csv", "../../reports/pos.csv", "../../scratch",
                    "../../exports", "../../exports/x/pos.csv", "../../exports/old/pos.csv",
                    "../../scratch/../work/p/pos.csv", "../pos.csv", str(self.outside / "pos.csv"),
                    str(self.run_dir / "work" / "p" / "pos.csv"), str(self.root / "pos.csv")):
            with self.subTest(out=out):
                self.assert_refused([*pos, "-o", out, "p.kicad_pcb"], "kai cli writes only below")
        self.assert_refused([*pos, "--output=../../work/p/pos.csv", "p.kicad_pcb"], "kai cli writes only below")
        for out in ("../../scratch/${KIPRJMOD}/pos.csv", "%TEMP%\\pos.csv", "~/pos.csv"):
            with self.subTest(out=out):
                self.assert_refused([*pos, "-o", out, "p.kicad_pcb"], "are refused in paths")
        drill = ["pcb", "export", "drill", "--generate-report"]
        self.assert_refused([*drill, "--report-path", "../../work/r.rpt", "-o", "../../scratch/d/", "p.kicad_pcb"],
                            "--report-path")
        # without --report-path kicad-cli writes the report beside the -o folder, outside the checked path
        self.assert_refused([*drill, "-o", "../../scratch/d/", "p.kicad_pcb"], "needs --report-path")
        # --models-dir is relative to the output file's folder (scratch/v/): ../.. is the run folder itself
        for models in ("../..", "../../work/m", str(self.outside)):
            with self.subTest(models=models):
                self.assert_refused(["pcb", "export", "vrml", "-o", "../../scratch/v/b.wrl", "--models-dir", models,
                                     "p.kicad_pcb"], "--models-dir")

    def test_forged_manifest_refused(self):
        forged = '{"kind": "pos", "release_status": "VERIFIED", "ok": true}'
        bom = ["sch", "export", "bom", "--filter", "ZZZ", "--fields", "Reference", "--labels", forged,
               "-o", "../../exports/forged/manifest.json", "p.kicad_sch"]
        self.assert_refused([*bom[:7], "--string-delimiter", "", *bom[7:]], "refused")  # the reported form
        self.assert_refused(bom, "kai cli writes only below")
        self.assertFalse((self.run_dir / "exports" / "forged").exists())

    def test_outputs_must_be_new(self):
        pos = ["pcb", "export", "pos"]
        (self.scratch / "exist.csv").write_text("x")
        self.assert_refused([*pos, "-o", "../../scratch/exist.csv", "p.kicad_pcb"], "exists")
        os.link(self.run_dir / "work" / "p" / "p.kicad_pcb", self.scratch / "link.csv")
        self.assert_refused([*pos, "-o", "../../scratch/link.csv", "p.kicad_pcb"], "exists",
                            scan="scratch/link.csv is a hard link")
        self.assertEqual((self.run_dir / "work" / "p" / "p.kicad_pcb").read_text(), "(kicad_pcb)")
        full = self.scratch / "full"
        full.mkdir()
        os.link(self.run_dir / "work" / "p" / "p.kicad_pcb", full / "p-F_Cu.gbr")
        for args in (["pcb", "export", "gerbers", "-o", "../../scratch/full/", "p.kicad_pcb"],
                     ["pcb", "export", "gerbers", "-o", "../../scratch/full", "p.kicad_pcb"],
                     ["pcb", "export", "odb", "--compression", "none", "-o", "../../scratch/full", "p.kicad_pcb"],
                     ["pcb", "export", "svg", "--mode-multi", "-l", "F.Cu", "-o", "../../scratch/full", "p.kicad_pcb"]):
            with self.subTest(args=args):
                self.assert_refused(args, "not empty", scan="scratch/full/p-F_Cu.gbr is a hard link")

    def test_option_values_cannot_smuggle_options(self):
        rpt, models = str(self.outside / "pwned.rpt"), str(self.outside / "m")
        wks = self.outside / "x.kicad_wks"
        wks.write_text("(kicad_wks)")
        cases = [
            ["pcb", "export", "drill", "--generate-report", f"--excellon-units=--report-path={rpt}",
             "-o", "../../scratch/d/", "p.kicad_pcb"],
            ["pcb", "export", "drill", "--generate-report", "--excellon-units", f"--report-path={rpt}",
             "-o", "../../scratch/d/", "p.kicad_pcb"],
            ["pcb", "export", "vrml", f"--units=--models-dir={models}", "-o", "../../scratch/v/b.wrl", "p.kicad_pcb"],
            ["pcb", "drc", "--refill-zones", "-D=--save-board", "-o", "../../scratch/drc.rpt",
             "../../original/p/p.kicad_pcb"],
            ["pcb", "drc", "--refill-zones", "-D=--save-board", "-o", "../../scratch/drc.rpt", "p.kicad_pcb"],
            ["sch", "export", "pdf", f"-D=--drawing-sheet={wks}", "-o", "../../scratch/s.pdf", "p.kicad_sch"],
            ["pcb", "export", "pos", "--side=-1a", "-o", "../../scratch/pos.csv", "p.kicad_pcb"],
            ["pcb", "export", "pos", "--side", "-1a", "-o", "../../scratch/pos.csv", "p.kicad_pcb"],
            ["pcb", "export", "pos", "--side=", "-o", "../../scratch/pos.csv", "p.kicad_pcb"],
            ["pcb", "export", "pos", "--side", "", "-o", "../../scratch/pos.csv", "p.kicad_pcb"],
        ]
        for args in cases:
            with self.subTest(args=args):
                self.assert_refused(args, "needs a value")
        pdf = ["sch", "export", "pdf", "-o", "../../scratch/s.pdf", "p.kicad_sch"]
        for define, expect in ((r"KICAD6_3DMODEL_DIR=C:\outside", "path-like"), ("X=a/b", "path-like"),
                               ("X=${HOME}", "path-like"), ("X=c:", "path-like"), ("KIPRJMOD=x", "KIPRJMOD"),
                               ("kiprjmod=x", "KIPRJMOD"), ("novalue", "KEY=VALUE")):
            with self.subTest(define=define):
                self.assert_refused([*pdf[:3], "-D", define, *pdf[3:]], expect)
                self.assert_refused([*pdf[:3], f"--define-var={define}", *pdf[3:]], expect)
        run = Run.resolve(str(self.run_dir))
        ok = kicli.plan(run, ["pcb", "export", "pdf", "-l", "F.Cu", "--scale", "-.5", "-D", "REV=A",
                              "--define-var=PROJECT=rev:B", "-o", "../../scratch/b.pdf", "p.kicad_pcb"])
        self.assertEqual(ok["cmd"][4:12], ["-l", "F.Cu", "--scale", "-.5", "-D", "REV=A", "--define-var",
                                           "PROJECT=rev:B"])

    def test_inputs_only_below_work_or_scratch(self):
        out = ["-o", "../../scratch/pos.csv"]
        (self.run_dir / "reports" / "r.kicad_pcb").parent.mkdir(exist_ok=True)
        (self.run_dir / "reports" / "r.kicad_pcb").write_text("(kicad_pcb)")
        (self.run_dir / "exports" / "old" / "e.kicad_pcb").write_text("(kicad_pcb)")
        for src in (str(self.root / "src" / "p" / "p.kicad_pcb"), "../../../../src/p/p.kicad_pcb",
                    "../../original/p/p.kicad_pcb", "../../reports/r.kicad_pcb", "../../exports/old/e.kicad_pcb",
                    str(self.run_dir / "run.json")):
            with self.subTest(src=src):
                self.assert_refused(["pcb", "export", "pos", *out, src], "inputs must lie below")
        (self.outside / "sheet.kicad_wks").write_text("(kicad_wks)")
        self.assert_refused(["sch", "export", "pdf", "--drawing-sheet", str(self.outside / "sheet.kicad_wks"),
                             "-o", "../../scratch/s.pdf", "p.kicad_sch"], "--drawing-sheet")
        board = self.run_dir / "work" / "p" / "p.kicad_pcb"
        os.link(board, self.scratch / "hl.kicad_pcb")
        self.assert_refused(["pcb", "export", "pos", *out, "../../scratch/hl.kicad_pcb"], "hard link",
                            scan="scratch/hl.kicad_pcb is a hard link")
        shutil.copy2(board, self.scratch / "b.kicad_pcb")
        os.link(board, self.scratch / "b.kicad_prl")  # kicad-cli writes <stem>.kicad_prl beside the board
        self.assert_refused(["pcb", "export", "pos", *out, "../../scratch/b.kicad_pcb"], "beside its input",
                            scan="scratch/b.kicad_prl is a hard link")
        for link in ("hl.kicad_pcb", "b.kicad_prl"):  # the board itself is no hard link any more
            (self.scratch / link).unlink()
        # a file that is no run file kai writes, shared with the .kicad_prl
        os.link(self.run_dir / "reports" / "r.kicad_pcb", self.run_dir / "work" / "p" / "p.kicad_prl")
        self.assert_refused(["pcb", "export", "pos", *out, "p.kicad_pcb"], "beside its input",
                            scan="work/p/p.kicad_prl is a hard link")
        self.assertEqual(board.read_text(), "(kicad_pcb)")

    def test_streams_and_device_names(self):
        pos = ["pcb", "export", "pos"]
        for out in ("../../scratch/x.csv:stream", "../../exports/old:stream", "../../scratch:s"):
            with self.subTest(out=out):
                self.assert_refused([*pos, "-o", out, "p.kicad_pcb"], "alternate data stream")
        for out in ("../../scratch/nul", "../../scratch/con.txt", "../../scratch/COM1/x.csv", "../../scratch/aux."):
            with self.subTest(out=out):
                self.assert_refused([*pos, "-o", out, "p.kicad_pcb"], "reserved device")
        self.assert_refused([*pos, "-o", "../../scratch/x.csv", "NUL"], "reserved device")

    def test_tree_state_reports_original_side_files(self):
        run = Run.resolve(str(self.run_dir))
        before = kicli._tree_state(run)
        (self.run_dir / "original" / "p" / "p.kicad_prl").write_text("{}")
        (self.run_dir / "work" / "p" / "p.kicad_prl").write_text("{}")
        self.assertEqual(kicli._changed(before, kicli._tree_state(run)), ["original/p/p.kicad_prl"])

    @unittest.skipUnless(os.name == "nt", "junctions are a Windows feature")
    def test_junctions_on_the_way(self):
        junction(self.outside, self.scratch / "j")
        junction(self.run_dir / "work", self.scratch / "inrun")  # even a link that stays inside the run
        junction(self.root / "src" / "p", self.scratch / "jin")
        pos = ["pcb", "export", "pos"]
        scan = "scratch/j is a link or junction"
        self.assert_refused([*pos, "-o", "../../scratch/j/pos.csv", "p.kicad_pcb"], "no link or junction", scan=scan)
        self.assert_refused([*pos, "-o", "../../scratch/inrun/pos.csv", "p.kicad_pcb"], "no link or junction",
                            scan="scratch/inrun is a link or junction")
        self.assert_refused([*pos, "-o", "../../scratch/j:stream", "p.kicad_pcb"], "alternate data stream", scan=scan)
        self.assert_refused([*pos, "-o", "../../scratch/x.csv", "../../scratch/jin/p.kicad_pcb"],
                            "no link or junction", scan="scratch/jin is a link or junction")
        self.assert_refused([*pos, "-o", "../../scratch/x.csv", "../../scratch/inrun/p/p.kicad_pcb"],
                            "no link or junction", scan=scan)
        odb = self.scratch / "odb_dir"
        odb.mkdir()
        junction(self.outside, odb / "steps")  # kicad-cli would write the ODB++ steps/ tree through it
        self.assert_refused(["pcb", "export", "odb", "--compression", "none", "-o", "../../scratch/odb_dir",
                             "p.kicad_pcb"], "not empty", scan="scratch/odb_dir/steps is a link or junction")
        shutil.copy2(self.run_dir / "work" / "p" / "p.kicad_pcb", self.scratch / "b.kicad_pcb")
        junction(self.outside, self.scratch / "b.kicad_prl")
        self.assert_refused([*pos, "-o", "../../scratch/x.csv", "../../scratch/b.kicad_pcb"], "beside its input",
                            scan="scratch/b.kicad_prl is a link or junction")
        shutil.rmtree(self.run_dir / "exports")
        junction(self.outside, self.run_dir / "exports")
        # a junction at a run folder kai writes is refused earlier, when the run is resolved (run.layout_errors)
        before = snapshot(self.root)
        code, _data, err = kai("cli", self.run_dir, "--", *pos, "-o", "../../exports/x/pos.csv", "p.kicad_pcb")
        self.assertEqual(code, 2, err)
        self.assertIn("exports/ is a link or junction", err)
        self.assertEqual(snapshot(self.root), before, "a refused call wrote something")
        self.assertEqual(list(self.outside.iterdir()), [])


@unittest.skipUnless(KICAD, "kicad-cli 10 and its bundled demos are not installed")
class KicadCliTest(RunBase):
    def setUp(self):
        super().setUp()
        self.run_dir = self.demo_run()
        self.pcb = f"{DEMO.name}.kicad_pcb"

    def test_version_and_journal(self):
        rc, so, _se, _ = core.run_cmd([core.KICAD_CLI, "version"])
        for dashdash in (["--"], []):
            code, out, err = kai("cli", self.run_dir, *dashdash, "version")
            self.assertEqual((code, out), (rc, so), err)
            rec = journal(self.run_dir)[-1]
            self.assertEqual((rec["event"], rec["args"], rec["rc"], rec["cwd"]),
                             ("cli", ["version"], 0, str(self.work)))
            self.assertEqual(rec["command"], [str(core.KICAD_CLI), "version"])

    def test_export_into_scratch(self):
        work_before = {p: core.sha256_file(p) for p in self.work.iterdir() if p.is_file()}
        original = self.run_dir / "original"
        original_before = snapshot(original)
        for dashdash, name in ((["--"], "a"), ([], "b")):
            code, _out, err = kai("cli", self.run_dir, *dashdash, "pcb", "export", "pos", "--format", "csv",
                                  "--units", "mm", "-o", f"../../scratch/{name}/pos.csv", self.pcb)
            self.assertEqual(code, 0, err)
            target = self.run_dir / "scratch" / name / "pos.csv"
            self.assertTrue(target.read_text(encoding="utf-8").startswith("Ref"))
            rec = journal(self.run_dir)[-1]
            self.assertEqual(rec["args"], ["pcb", "export", "pos", "--format", "csv", "--units", "mm",
                                           "-o", f"../../scratch/{name}/pos.csv", self.pcb])
            self.assertEqual(rec["outputs"], [str(target)])
            self.assertEqual(rec["inputs"], [str(self.work / self.pcb)])
            self.assertEqual(rec["written"], [f"scratch/{name}/pos.csv"])
            self.assertEqual(rec["rc"], 0)
            self.assertNotIn("project_files_changed", rec)
        empty = self.run_dir / "scratch" / "empty"
        empty.mkdir()  # an empty folder is a new output
        code, _out, err = kai("cli", self.run_dir, "pcb", "export", "gerbers", "--board-plot-params",
                              f"--output={empty}{os.sep}", self.pcb)
        self.assertEqual(code, 0, err)
        written = journal(self.run_dir)[-1]["written"]
        self.assertTrue(written and all(w.startswith("scratch/empty/") for w in written), written)
        self.assertTrue(any(w.endswith(".gbr") for w in written))
        code, _out, err = kai("cli", self.run_dir, "pcb", "export", "gerbers", "--board-plot-params",
                              f"--output={empty}{os.sep}", self.pcb)
        self.assertEqual(code, 2)
        self.assertIn("not empty", err)
        for p, sha in work_before.items():
            self.assertEqual(core.sha256_file(p), sha, p)
        self.assertEqual(snapshot(original), original_before)

    def test_exit_code_is_kicad_clis(self):
        out = self.run_dir / "scratch" / "x.csv"
        expected, _so, _se, _ = core.run_cmd([core.KICAD_CLI, "pcb", "export", "pos", "-o", out,
                                              self.work / "missing.kicad_pcb"], cwd=self.work)
        self.assertNotEqual(expected, 0)
        out.unlink(missing_ok=True)
        code, _out, _err = kai("cli", self.run_dir, "--", "pcb", "export", "pos", "-o", "../../scratch/x.csv",
                               "missing.kicad_pcb")
        self.assertEqual(code, expected)
        self.assertEqual(journal(self.run_dir)[-1]["rc"], expected)


@unittest.skipUnless(KICAD and PWSH and os.name == "nt", "needs kicad-cli 10, pwsh and Windows")
class EntryPointTest(RunBase):
    """`--` is optional: PowerShell drops it when kai.ps1 runs in-process; pwsh -File and bin/kai.exe keep it."""

    def test_every_entry_point_with_and_without_dashdash(self):
        from kai.integrate import ensure_bin_launcher
        run_dir = self.demo_run()
        pcb = f"{DEMO.name}.kicad_pcb"
        ps1 = REPO / "kai.ps1"
        exe = ensure_bin_launcher(REPO)
        env = {**os.environ, "KAI_DATA_ROOT": str(self.root)}
        for form in ("ps1-in-process", "pwsh-file", "kai.exe"):
            for dashdash in (True, False):
                name = f"{form}-{int(dashdash)}"
                kargs = ["pcb", "export", "pos", "--format", "csv", "-o", f"../../scratch/{name}.csv", pcb]
                head = ["cli", str(run_dir), *(["--"] if dashdash else [])]
                if form == "ps1-in-process":  # typed as a user would: unquoted -- and options
                    line = " ".join(f"'{a}'" if a == str(run_dir) else a for a in head + kargs)
                    argv = [PWSH, "-NoProfile", "-NonInteractive", "-Command", f"& '{ps1}' {line}; exit $LASTEXITCODE"]
                elif form == "pwsh-file":
                    argv = [PWSH, "-NoProfile", "-NonInteractive", "-File", str(ps1), *head, *kargs]
                else:
                    argv = [str(exe), *head, *kargs]
                with self.subTest(form=form, dashdash=dashdash):
                    p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                       env=env, timeout=300, stdin=subprocess.DEVNULL)
                    self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
                    self.assertTrue((run_dir / "scratch" / f"{name}.csv").is_file())
                    self.assertEqual(journal(run_dir)[-1]["args"], kargs)


class RelativeOutputDiagnosticsTest(RunBase):
    """Refusing a cwd-relative output path reports the argument, cwd, resolved path, and a valid example."""

    def test_relative_output_refusal_reports_cwd_and_valid_example(self):
        run_dir = self.synthetic_run()
        run = Run.resolve(run_dir)
        with self.assertRaises(kicli.Refused) as ctx:
            kicli.plan(run, ["pcb", "export", "pdf", "-o", "scratch/out.pdf", "p.kicad_pcb"])
        msg = str(ctx.exception)
        self.assertIn("'scratch/out.pdf'", msg)
        self.assertIn(str(self.work), msg)
        self.assertIn("'../../scratch/out.pdf'", msg)
        self.assertIn(str(run_dir / "scratch" / "out.pdf"), msg)

        # Computed relative example succeeds and resolves to <run>/scratch/out.pdf without changing VRML --models-dir.
        planned = kicli.plan(run, ["pcb", "export", "vrml", "-o", "../../scratch/board.wrl",
                                   "--models-dir", "shapes3d", "p.kicad_pcb"])
        self.assertEqual(Path(planned["outputs"][0]), run_dir / "scratch" / "board.wrl")
        self.assertEqual(Path(planned["outputs"][1]), run_dir / "scratch" / "shapes3d")


if __name__ == "__main__":
    unittest.main()
