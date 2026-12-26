"""CLI smoke tests for kai.cli.main, its subcommands and the Windows launcher."""
import io
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from kai import cli  # noqa: E402

COMMANDS = ["init", "start", "libcheck", "profile", "erc", "netlist", "drc", "facts", "context", "pins", "datasheets", "happy",
            "review", "review-merge", "diff", "verify-source", "classify", "bench-prep", "gate", "route", "refine",
            "reevaluate", "compare", "inefficiency", "optimize", "accept", "edit", "place", "fillet", "rollback",
            "cli", "export", "pcb", "job", "source-apply", "impact", "campaign", "rules", "advisory", "evidence",
            "disposition", "final", "report", "status", "list", "close", "integrate", "doctor", "pdftotext"]


def run_main(argv):
    out = io.StringIO()
    with redirect_stdout(out):
        try:
            cli.main(argv)
        except SystemExit as exc:
            return exc.code, out.getvalue()
    return None, out.getvalue()


class CliHelpTest(unittest.TestCase):
    def test_help_describes_benchmark_scope_and_plan_only_limits(self):
        code, text = run_main(["--help"])
        self.assertEqual(code, 0)
        help_text = " ".join(text.split())
        self.assertIn("tracks and vias", help_text)
        self.assertNotIn("strip all copper", help_text)
        limits = help_text.rsplit("--plan-only ", 1)[-1]
        self.assertIn("rules refresh", limits)
        self.assertIn("integrate install", limits)

    def test_top_level_help_lists_every_command(self):
        code, text = run_main(["--help"])
        self.assertEqual(code, 0)
        self.assertTrue(text.startswith("usage: kai "))
        self.assertIn("KiCad schematic verification and routing workbench", text)
        usage = text.split("\n\n", 1)[0]
        choices = re.search(r"\{([^}]*)\}", usage).group(1)
        self.assertEqual(re.sub(r"\s+", "", choices).split(","), COMMANDS)

    def test_every_subcommand_help_exits_zero(self):
        for name in COMMANDS:
            with self.subTest(command=name):
                code, text = run_main([name, "--help"])
                self.assertEqual(code, 0)
                self.assertTrue(text.startswith(f"usage: kai {name}"))

    def test_entry_point_script(self):
        p = subprocess.run([sys.executable, "-X", "utf8", "-m", "kai", "--help"],
                           capture_output=True, text=True, encoding="utf-8", timeout=120, cwd=REPO)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.startswith("usage: kai "))
        self.assertIn("doctor", p.stdout)
        self.assertIn("pdftotext", p.stdout)

    def test_pdftotext_subcommand_forwards_poppler_flags_and_stdout_dash(self):
        from unittest import mock
        from kai import pdfshim
        with mock.patch.object(pdfshim, "pdftotext_main", return_value=0) as mocked:
            rc = cli.main(["pdftotext", "-f", "2", "-l", "3", "-layout", "datasheet.pdf", "-"])
        self.assertEqual(rc, 0)
        mocked.assert_called_once_with(["-f", "2", "-l", "3", "-layout", "datasheet.pdf", "-"])

        with mock.patch.object(pdfshim, "pdftotext_main", return_value=0) as mocked2:
            rc2 = cli.main(["pdftotext", "datasheet.pdf", "out.txt"])
        self.assertEqual(rc2, 0)
        mocked2.assert_called_once_with(["datasheet.pdf", "out.txt"])

    def test_bin_kai_exe_propagates_exit_codes_blocks_metachar_injection_and_resists_cwd_shadowing(self):
        import os
        import tempfile
        from kai import integrate
        if os.name != "nt":
            self.skipTest("bin/kai.exe is Windows-only")
        venv_kai = REPO / ".venv" / "Scripts" / "kai.exe"
        if not venv_kai.is_file():
            self.skipTest("installed .venv/Scripts/kai.exe not present")
        exe_path = str(integrate.ensure_bin_launcher(REPO))
        self.assertFalse((REPO / "bin" / "kai.cmd").exists(), "legacy bin/kai.cmd must not exist")
        with tempfile.TemporaryDirectory() as tmp:
            # Plant poisoned kai.py and json.py in cwd to verify isolation.
            (Path(tmp) / "kai.py").write_text("raise RuntimeError('cwd kai.py shadowed package')\n", encoding="utf-8")
            (Path(tmp) / "json.py").write_text("raise RuntimeError('cwd json.py shadowed stdlib')\n", encoding="utf-8")
            ok = subprocess.run([exe_path, "--help"],
                                cwd=tmp, capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
            self.assertIn("usage: kai ", ok.stdout)
            # Non-zero exit code MUST propagate AND cmd metacharacters (&, |) must be passed verbatim (never executed).
            bad = subprocess.run([exe_path, "doctor", "x&echo.INJECTED_MARKER", "--reason", "R&D|findstr"],
                                 cwd=tmp, capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(bad.returncode, 2, bad.stderr + bad.stdout)
            self.assertIn("x&echo.INJECTED_MARKER", bad.stderr)
            self.assertNotIn("INJECTED_MARKER\n", bad.stdout)


if __name__ == "__main__":
    unittest.main()
