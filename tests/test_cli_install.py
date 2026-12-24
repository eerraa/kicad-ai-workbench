"""Default CLI import boundary and optional dependency contracts."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tomllib
import unittest

from kai import integrate

ROOT = Path(__file__).resolve().parents[1]


class CliInstall(unittest.TestCase):
    def test_cli_starts_without_server_modules(self):
        snippet = """
import sys
for name in ('mcp', 'mcp_types', 'kicad_tools', 'kai.mcp_server', 'kai.mcp_probe'):
    sys.modules[name] = None
from kai.cli import main
sys.exit(main(['doctor', '--quick']))
"""
        result = subprocess.run([sys.executable, "-X", "utf8", "-c", snippet], cwd=ROOT, timeout=30,
                                capture_output=True, text=True, encoding="utf8")
        self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertTrue(result.stdout.startswith("{"), result.stderr)
        info = json.loads(result.stdout)["capabilities"]
        self.assertIn("analysis", info)
        self.assertFalse(info["png"]["execution_verified"])
        self.assertNotIn("mcp", info)

    def test_version_matches_release_metadata(self):
        from kai import __version__
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]
        self.assertEqual(__version__, project["version"])
        output = subprocess.check_output([sys.executable, "-m", "kai", "--version"], text=True, timeout=30)
        self.assertEqual(output.strip(), f"kai {__version__}")

    def test_cli_only_installer(self):
        from importlib.util import find_spec
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]
        self.assertEqual(set(project["scripts"]), {"kai", "kai-pdftotext", "kai-pdfinfo"})
        extras = project["optional-dependencies"]
        self.assertEqual(extras["analysis"], ["kicad-tools==0.27.0"])
        self.assertNotIn("mcp", str(extras).lower())
        self.assertFalse(any(d.startswith(("mcp", "kicad-tools")) for d in project["dependencies"]))
        for name in ("kai.mcp_server", "kai.mcp_probe", "kai.mcp_preflight", "kai._mcp_capture"):
            self.assertIsNone(find_spec(name))
        script = (ROOT / "setup.ps1").read_text(encoding="utf8")
        for token in ("$WithMcp", "$WithAuxMcp", "$Register", "$TrustProject", "$PreApproveTools"):
            self.assertNotIn(token, script)

    def test_only_skill_and_path_are_installable(self):
        import argparse
        import contextlib
        parser = argparse.ArgumentParser()
        integrate.add_parser(parser.add_subparsers())
        for action in ("install", "uninstall"):
            for target in ("claude", "codex", "pi", "antigravity"):
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    parser.parse_args(["integrate", action, target])
            for target in ("path", "skill"):
                args = parser.parse_args(["integrate", action, target])
                self.assertEqual((args.integrate_cmd, args.target), (action, target))
