"""Setup script contract tests: non-invasive defaults, opt-in delegation to `kai integrate`, no destructive deletes."""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PWSH = shutil.which("pwsh")


@unittest.skipUnless(PWSH, "PowerShell 7 is not installed")
class SetupScriptContractTest(unittest.TestCase):
    def test_setup_ps1_parses_cleanly_and_has_no_unconditional_codex_delete(self):
        script = (REPO / "setup.ps1").read_text(encoding="utf-8")
        # Must not unconditionally delete .codex/config.toml or render legacy skill copies in default path.
        self.assertNotIn("legacyCodexCfg", script)
        self.assertNotIn("render_skill", script)
        # Must have opt-in switches rather than mandatory MSVC/Freerouting/PyMuPDF.
        for switch in ("$WithFreerouting", "$WithNative", "$WithAnalysis", "$WithPyMuPDF",
                       "$GlobalSkill", "$AddToPath"):
            self.assertIn(switch, script)
        cmd = (
            "$errors = $null; "
            "[System.Management.Automation.Language.Parser]::ParseFile($env:TEST_SETUP, [ref]$null, [ref]$errors) | Out-Null; "
            "if ($errors.Count -gt 0) { throw ($errors | Out-String) }"
        )
        res = subprocess.run(
            [PWSH, "-NoProfile", "-NonInteractive", "-Command", cmd],
            env={**os.environ, "TEST_SETUP": str(REPO / "setup.ps1")},
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_lock_json_has_no_unused_native_extra_and_marks_agpl_pymupdf_optional(self):
        lock = json.loads((REPO / "tools" / "lock.json").read_text(encoding="utf-8"))
        self.assertNotIn("native", lock["kicad_tools"]["pip"])
        self.assertTrue(lock["kicad_tools"].get("optional"))
        self.assertTrue(lock["pymupdf"].get("optional"))
        self.assertTrue(lock["freerouting"].get("optional"))
        self.assertTrue(lock["jre"].get("optional"))
        self.assertRegex(lock["pypdf"]["pip"], r"^pypdf==\d+\.\d+\.\d+$")
