"""Offline regression coverage for source installs, upgrades and portable packaging."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

REPO = Path(__file__).resolve().parents[1]


def script(name):
    spec = importlib.util.spec_from_file_location(name, REPO / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup = script("bootstrap")
release = script("package_release")


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "portable 한글"
        (self.root / "tools").mkdir(parents=True)
        skill = self.root / "skills/kicad-verify-route/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.touch()

    def test_source_archive_and_explicit_release_are_portable(self):
        self.assertTrue(setup.check_layout(self.root))
        (self.root / ".git").mkdir()
        self.assertFalse(setup.check_layout(self.root))
        (self.root / ".kai-portable").write_bytes(b"1")
        self.assertTrue(setup.check_layout(self.root))
        (self.root / "bin").mkdir()
        (self.root / "bin/kai.exe").touch()
        with self.assertRaisesRegex(ValueError, "old bin/kai.exe"):
            setup.check_layout(self.root)

    def test_linked_settings_cannot_overwrite_another_file(self):
        outside = self.root.parent / "keep"
        outside.write_bytes(b"do not replace")
        (self.root / "kai.settings.json").hardlink_to(outside)
        with self.assertRaisesRegex(ValueError, "linked"):
            setup.check_layout(self.root)
        self.assertEqual(outside.read_bytes(), b"do not replace")

    def test_cli_and_separate_python_must_be_matching_kicad_10_0(self):
        def output(version):
            return subprocess.CompletedProcess([], 0, stdout=version)

        for versions in (["9.0.2"], ["10.1.1"], ["10.0.4", "9.0.2"], ["10.0.4", "10.0.3"]):
            with self.subTest(versions=versions), patch.object(subprocess, "run", side_effect=map(output, versions)):
                with self.assertRaisesRegex(ValueError, "KiCad"):
                    setup.check_kicad(self.root, "system-python", self.root)
        with patch.object(subprocess, "run", side_effect=map(output, ["10.0.9", "10.0.9+1"])) as probe:
            setup.check_kicad(self.root, "system-python", self.root)
            self.assertEqual(probe.call_args.args[0][0], "system-python")
            self.assertIn("import pcbnew", probe.call_args.args[0][-1])
            config = Path(probe.call_args.kwargs["env"]["KICAD_CONFIG_HOME"])
            cwd = Path(probe.call_args.kwargs["cwd"])
            self.assertEqual(cwd.parent, self.root)
            if config.is_relative_to("/proc/self/cwd"):
                config = cwd / config.relative_to("/proc/self/cwd")
            self.assertEqual(config, cwd / "config")

    def test_pinned_archive_hash_and_commit_before_install(self):
        pin = json.loads((REPO / "tools/lock.json").read_bytes())["kicad_happy"]
        path = self.root / "tools/kicad-happy"
        data = io.BytesIO()
        with ZipFile(data, "w") as archive:
            archive.comment = pin["commit"].encode()
            archive.writestr(f"kicad-happy-{pin['commit']}/skills/kicad/scripts/analyze_schematic.py", b"# ok")
        with patch.object(setup, "urlopen", return_value=io.BytesIO(data.getvalue())):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                setup.install_happy(path, pin)
        self.assertFalse(path.exists())
        test_pin = dict(pin, sha256=hashlib.sha256(data.getvalue()).hexdigest())
        with patch.object(setup, "urlopen", return_value=io.BytesIO(data.getvalue())) as download:
            setup.install_happy(path, test_pin)
            setup.install_happy(path, test_pin)
            download.assert_called_once()
        with self.assertRaisesRegex(ValueError, "existing"):
            setup.install_happy(path, pin)

    def test_repeat_move_and_rollback_without_touching_private_data(self):
        for name in ("runs", "archive", ".kai-state"):
            (self.root / name).mkdir()
            (self.root / name / "keep").write_bytes(b"retain")
        calls = []

        def fake_uv(cmd, *, cwd, check):
            calls.append(cmd[1])
            if cmd[1] == "venv":
                venv = cwd / ".venv"
                (venv / setup.SCRIPTS).mkdir(parents=True)
                (venv / setup.SCRIPTS / f"python{setup.EXE}").touch()
                (venv / "pyvenv.cfg").write_text("version_info = 3.12.16\n")
            else:
                (cwd / ".venv" / setup.SCRIPTS / f"kai{setup.EXE}").touch()

        def install(root):
            python = setup.install_env(root, "3.12.16", ["render-cairo"], True)
            self.assertFalse(python.with_name(f"kai{setup.EXE}").exists())
            self.assertEqual((root / ".venv/.kai-root").read_bytes(), str(root).encode())

        with patch.object(subprocess, "run", side_effect=fake_uv):
            install(self.root)
            install(self.root)
            moved = self.root.rename(self.root.parent / "moved")
            with patch.object(subprocess, "run", side_effect=OSError("failed")), self.assertRaises(OSError):
                install(moved)
            self.assertEqual((moved / ".venv/.kai-root").read_bytes(), str(self.root).encode())
            install(moved)
        self.assertEqual(calls, ["venv", "pip", "pip", "venv", "pip"])
        for name in ("runs", "archive", ".kai-state"):
            self.assertEqual((moved / name / "keep").read_bytes(), b"retain")

    def test_package_contains_only_committed_public_members_and_uses_relative_launchers(self):
        private = {"runs/x/notes.md", "archive/x", ".kai-state/tmp/log", ".venv/bin/python", "bin/kai.exe",
                   "kai.settings.json", "profiles/local/a.json", "datasheets/private.pdf", "tools/jre/bin/java",
                   "examples/other.kicad_pcb", "src/kai/../../runs/hidden.py"}
        archive = io.BytesIO()
        with ZipFile(archive, "w") as zipped:
            for name in release.ENTRYPOINTS:
                zipped.writestr(name, (REPO / name).read_bytes())
        listing = "".join(f"100644 blob 123\t{n}\0" for n in release.ENTRYPOINTS | private)
        target = self.root / "release.zip"
        with patch.object(subprocess, "check_output", side_effect=[b"a" * 40, listing.encode(), archive.getvalue()]):
            release.build(target)
        with ZipFile(target) as contents:
            names = {n.split("/", 1)[1] for n in contents.namelist()}
            self.assertEqual(names, release.ENTRYPOINTS | {".kai-portable"})
            prefix = contents.namelist()[0].split("/")[0]
            self.assertEqual(contents.read(f"{prefix}/.kai-portable"), b"1")
            for name in ("setup.sh", "bin/kai"):
                self.assertTrue((contents.getinfo(f"{prefix}/{name}").external_attr >> 16) & 0o100)
