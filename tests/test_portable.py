"""Storage boundary tests using an extracted source tree and synthetic run metadata."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


class PortableTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.parent = Path(td.name).resolve()
        self.release = self.parent / "workbench 한글"
        self.outside = self.parent / "outside"
        self.outside.mkdir()
        self.cwd = self.parent / "caller"
        self.cwd.mkdir()
        shutil.copytree(REPO / "src/kai", self.release / "src/kai",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copyfile(REPO / "pyproject.toml", self.release / "pyproject.toml")
        (self.release / "kai.settings.json").write_text(
            json.dumps({"data_root": str(self.outside), "kicad_settings_version": str(self.outside)}))
        self.env = dict(os.environ)
        for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR",
                    "KAI_WORKBENCH", "KAI_DATA_ROOT", "KAI_PDFTEXT_CACHE", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            self.env[key] = str(self.outside)
        self.env["KAI_SETTINGS_FILE"] = str(self.outside / "stale-settings.json")

    def execute(self, script, *args, ok=True):
        code = "import sys; sys.path.insert(0, sys.argv.pop(1))\n" + script
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                                 str(self.release / "src"), *args], cwd=self.cwd,
                                env=self.env, capture_output=True, encoding="utf-8", timeout=60)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def cli(self, *args, ok=True):
        return self.execute("from kai.cli import main; sys.exit(main())", *args, ok=ok)

    def test_unmarked_source_then_moved_distribution_is_cwd_and_override_independent(self):
        first = json.loads(self.cli("integrate", "status").stdout)
        self.assertEqual(Path(first["data_root"]["path"]), self.release)
        self.assertFalse((self.release / ".kai-state").exists())
        self.assertFalse((self.release / "runs").exists())
        (self.release / ".kai-portable").write_text("1")
        (self.release / ".git").mkdir()
        self.release = self.release.rename(self.parent / "moved release")
        quick = json.loads(self.cli("doctor", "--quick", ok=False).stdout)
        self.assertEqual(quick["install"]["type"], "portable")
        self.assertFalse((self.release / ".kai-state").exists())
        root = quick["data_root"]
        self.assertTrue(root["portable"])
        self.assertEqual(Path(root["path"]), self.release)
        self.assertEqual(Path(root["runs"]), self.release / "runs")
        self.assertEqual(Path(root["archive"]), self.release / "archive")
        for key in ("tmp", "kicad_config", "datasheets", "shims"):
            self.assertTrue(Path(root[key]).is_relative_to(self.release / ".kai-state"), key)
        run = self.release / "runs" / "fixture"
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"project_rel_dir": "p", "project_name": "p",
                                                   "copied_dirs": ["p"]}))
        (self.cwd / run.name).mkdir()
        status = json.loads(self.cli("status", run.name).stdout)
        self.assertEqual(Path(status["run"]), run)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_child_and_python_tempfiles_are_pinned(self):
        result = self.execute("""
import json, os, tempfile
from kai import core, pdfshim, portable
portable.prepare(core.PORTABLE)
with tempfile.TemporaryDirectory() as directory:
    rc, out, err, _ = core.run_cmd(
        [sys.executable, "-I", "-c", "import json,os,tempfile; print(json.dumps([os.environ.get(k) "
         "for k in ('KAI_WORKBENCH','KAI_DATA_ROOT','TEMP','TMP','TMPDIR','KICAD_CONFIG_HOME',"
         "'KICAD_CACHE_HOME','KAI_PDFTEXT_CACHE','XDG_DATA_HOME','APPDATA')] + [tempfile.gettempdir()]))"],
        env={"KAI_DATA_ROOT": os.environ["HOME"], "TMPDIR": os.environ["HOME"]})
    assert rc == 0, err
    print(json.dumps([directory, str(pdfshim.CACHE_ROOT), *json.loads(out)]))
""")
        paths = [Path(p) for p in json.loads(result.stdout)]
        self.assertEqual(paths[2:4], [self.release, self.release])
        for path in paths[:2] + paths[4:]:
            self.assertTrue(path.is_relative_to(self.release / ".kai-state"), path)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_worker_cannot_select_another_run_through_inherited_tmpdir(self):
        output = self.execute("""
from kai import core, portable
tmp = core.RUNS / "this-run" / "scratch" / "jobs" / "test" / "tmp"
env = {"TMPDIR": str(core.RUNS / "foreign-run")}
portable.pin_environment(env, core.PORTABLE, tmp, worker=True)
assert all(env[name] == str(tmp) for name in ("TEMP", "TMP", "TMPDIR"))
assert not (core.RUNS / "foreign-run").exists()
""")
        self.assertFalse(output.stderr)

    @unittest.skipUnless(sys.platform == "linux", "Linux shell launcher")
    def test_linux_launcher_uses_this_release_via_symlink_and_rejects_moved_venv(self):
        launcher = self.release / "bin/kai"
        launcher.parent.mkdir()
        shutil.copyfile(REPO / "bin/kai", launcher)
        launcher.chmod(0o755)
        alias = self.cwd / "kai"
        alias.symlink_to(launcher)
        python = self.release / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        python.chmod(0o755)
        pin = self.release / ".venv/.kai-root"
        pin.write_text(str(self.release), encoding="utf-8")
        (self.cwd / "kai.py").write_text("raise RuntimeError('cwd shadow')")
        self.env["PYTHONPATH"] = str(self.cwd)

        def launch():
            return subprocess.run([alias, "integrate", "status"], cwd=self.cwd, env=self.env,
                                  capture_output=True, encoding="utf-8", timeout=60)

        result = launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(json.loads(result.stdout)["workbench"]), self.release)
        pin.write_text(str(self.outside), encoding="utf-8")
        failure = launch()
        self.assertEqual(failure.returncode, 2)
        self.assertIn("Rerun setup.sh", failure.stderr)

    @unittest.skipUnless(os.name == "posix", "POSIX directory permissions")
    def test_read_only_release_fails_before_any_probe_or_fallback(self):
        self.release.chmod(0o555)
        try:
            result = self.cli("doctor", ok=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("not writable", result.stderr)
            self.assertFalse((self.release / ".kai-state").exists())
            self.assertEqual(list(self.outside.iterdir()), [])
        finally:
            self.release.chmod(0o700)

    def test_refuses_links_and_wrong_entry_types_without_fallback(self):
        for rel in ("runs", "archive", ".kai-state", ".kai-state/tmp", ".kai-state/kicad-config"):
            with self.subTest(rel=rel):
                at = self.release / rel
                at.parent.mkdir(parents=True, exist_ok=True)
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(self.outside), str(at))
                else:
                    at.symlink_to(self.outside, target_is_directory=True)
                failure = self.cli("doctor", ok=False)
                self.assertEqual(failure.returncode, 2)
                self.assertIn("unsafe portable storage", failure.stderr)
                self.assertEqual(list(self.outside.iterdir()), [])
                if os.name == "nt":
                    at.rmdir()
                else:
                    at.unlink()
        (self.release / "archive").write_text("preserve")
        failure = self.cli("list", ok=False)
        self.assertEqual(failure.returncode, 2)
        self.assertEqual((self.release / "archive").read_text(), "preserve")
        self.assertFalse((self.release / "runs").exists())

    def test_refused_write_probe_leaves_existing_data_intact(self):
        old = self.release / "runs" / "old"
        old.mkdir(parents=True)
        result = self.execute("""
from unittest.mock import patch
from kai import core, portable
with patch.object(portable.tempfile, "NamedTemporaryFile", side_effect=PermissionError("read only")):
    portable.prepare(core.PORTABLE)
""", ok=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not writable", result.stderr)
        self.assertTrue(old.is_dir())
        self.assertFalse((self.release / ".kai-state").exists())
        self.assertEqual(list(self.outside.iterdir()), [])

    @unittest.skipUnless(sys.platform == "linux", "Linux KiCad locale handling")
    def test_linux_config_paths_stay_inside_non_ascii_release(self):
        self.execute("""
from kai import core, portable
from pathlib import Path
import os
portable.prepare(core.PORTABLE)
env = core.tool_env()
with portable.kicad_environment(env) as child:
    for key in ("KICAD_CONFIG_HOME", "KICAD_CACHE_HOME", "TMPDIR", "XDG_DATA_HOME"):
        assert child[key].isascii()
        assert Path(child[key]).resolve() == Path(env[key]), key
    config = child["KICAD_CONFIG_HOME"]
assert not os.path.exists(config)
""")
