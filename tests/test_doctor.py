"""kai doctor's report of leftovers outside the workbench (report.outside_traces). Synthetic folders; no KiCad
needed. Nothing is deleted, links are not followed and a UNC folder is never touched."""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import report  # noqa: E402


def link_dir(target: Path, at: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(at))
    else:
        os.symlink(target, at, target_is_directory=True)


class OutsideTracesTest(unittest.TestCase):
    def test_doctor_ok_matches_existing_exit_verdict(self):
        from kai import integrate
        with tempfile.TemporaryDirectory() as t:
            empty_home = Path(t) / "home"
            empty_home.mkdir()
            with mock.patch.object(report, "run_cmd", return_value=(0, "10.0.1", "", 0)), \
                    mock.patch.object(report, "tool_versions", return_value={}), \
                    mock.patch.object(report, "ensure_kicad_config", return_value=Path(t)), \
                    mock.patch.object(report, "artifacts", return_value={}), \
                    mock.patch.object(report, "data_root_info", return_value={"path": t, "in_checkout": False}), \
                    mock.patch.object(report, "FREEROUTING_JAR", Path(t) / "missing.jar"), \
                    mock.patch.object(report, "HAPPY_SCRIPTS", Path(t) / "missing-happy"), \
                    mock.patch.object(report, "_native_kernel_status", return_value="absent"), \
                    mock.patch.object(integrate, "_home_dir", return_value=empty_home), \
                    mock.patch.object(report, "print_json") as output:
                rc = report.cmd_doctor(object())
            checks = output.call_args.args[0]
            self.assertEqual(checks["mode"], "full")
            self.assertEqual(checks["ok"], rc == 0)
            self.assertIn("version", checks)
            self.assertIn("install", checks)
            self.assertIn("paths", checks)
            self.assertIn("settings", checks)
            self.assertIn("optional", checks)
            self.assertEqual(checks["optional"]["freerouting_jar"], "absent")
            self.assertEqual(checks["optional"]["native_route"], "absent")
            self.assertIn("artifacts", checks)

    def test_doctor_warns_when_data_root_inside_checkout(self):
        from kai import integrate
        with tempfile.TemporaryDirectory() as t:
            empty_home = Path(t) / "home"
            empty_home.mkdir()
            with mock.patch.object(report, "run_cmd", return_value=(0, "10.0.1", "", 0)), \
                    mock.patch.object(report, "tool_versions", return_value={}), \
                    mock.patch.object(report, "ensure_kicad_config", return_value=Path(t)), \
                    mock.patch.object(report, "artifacts", return_value={}), \
                    mock.patch.object(report, "data_root_info", return_value={"path": t, "in_checkout": True}), \
                    mock.patch.object(integrate, "_home_dir", return_value=empty_home), \
                    mock.patch.object(report, "print_json") as output:
                report.cmd_doctor(object())
            checks = output.call_args.args[0]
            self.assertTrue(any("inside the Git checkout" in w for w in checks["warnings"]), checks["warnings"])

    def test_doctor_quick_is_read_only_skips_heavy_probes_and_detects_skill_drift(self):
        import types
        from kai import integrate
        with tempfile.TemporaryDirectory() as t:
            empty_home = Path(t) / "home"
            empty_home.mkdir()
            fake_cli = Path(t) / "kicad-cli.exe"
            fake_cli.write_bytes(b"")
            args = types.SimpleNamespace(quick=True)
            with mock.patch.object(report, "KICAD_CLI", fake_cli), \
                    mock.patch.object(report, "run_cmd", side_effect=AssertionError("quick must not run subprocesses")), \
                    mock.patch.object(report, "ensure_kicad_config", side_effect=AssertionError("quick must be read-only")), \
                    mock.patch.object(report, "tool_versions", side_effect=AssertionError("quick must skip tool_versions")), \
                    mock.patch.object(report, "artifacts", side_effect=AssertionError("quick must skip artifacts")), \
                    mock.patch.object(report, "data_root_info", return_value={"path": t, "in_checkout": False}), \
                    mock.patch.object(integrate, "_home_dir", return_value=empty_home), \
                    mock.patch.object(report, "print_json") as output:
                rc = report.cmd_doctor(args)
            checks = output.call_args.args[0]
            self.assertEqual(rc, 0)
            self.assertTrue(checks["ok"])
            self.assertEqual(checks["mode"], "quick")
            self.assertIsNone(checks["skill"]["matches_cli"])
            for key in ("skill_dir", "skill_md", "skill_references", "profiles", "datasheets_seed",
                        "datasheets_cache", "native_kernels", "kicad_happy_skill", "kicad_happy_deep_review",
                        "kicad_happy_datasheets_skill"):
                self.assertIn(key, checks["paths"])
            self.assertNotIn("artifacts", checks)
            self.assertNotIn("isolated_kicad_config", checks)

            # Simulate stale copied global skill -> quick mode must fail with exit 1 and warning.
            stale_dir = empty_home / ".agents" / "skills" / "kicad-verify-route"
            stale_dir.mkdir(parents=True)
            (stale_dir / "SKILL.md").write_text("stale content", encoding="utf-8")
            with mock.patch.object(report, "KICAD_CLI", fake_cli), \
                    mock.patch.object(report, "data_root_info", return_value={"path": t, "in_checkout": False}), \
                    mock.patch.object(integrate, "_home_dir", return_value=empty_home), \
                    mock.patch.object(report, "print_json") as output2:
                rc2 = report.cmd_doctor(args)
            checks2 = output2.call_args.args[0]
            self.assertEqual(rc2, 1)
            self.assertFalse(checks2["ok"])
            self.assertFalse(checks2["skill"]["matches_cli"])
            self.assertTrue(any("differs from this CLI" in w for w in checks2["warnings"]), checks2["warnings"])

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.local, self.temp = self.root / "Local", self.root / "Temp2"
        for d in ("KiCad/10.0/3d", "KiCad/9.0", "KiCad/10.0-20261008-backup/sub", "freerouting/logs", "Temp"):
            (self.local / d).mkdir(parents=True)
        (self.local / "KiCad/10.0/3d/cache.bin").write_bytes(b"x" * 10)
        (self.local / "KiCad/10.0-20261008-backup/sub/lib.kicad_sym").write_bytes(b"x" * (3 * 2**20))
        (self.local / "freerouting/logs/freerouting.log").write_text("log")
        self.temp.mkdir()
        (self.temp / "kai-pdftext-cache").mkdir()
        (self.temp / "kai-pdftext-cache/a.json").write_bytes(b"x" * 2**20)
        (self.temp / "board.SES").write_text("(session)")
        (self.temp / "kicad_migration_20261004").mkdir()
        (self.temp / "unrelated.txt").write_text("keep")
        (self.temp / ".ses").write_text("1793212377173\nEBC677A5-06F5-4241-929F-FC829F04C1FD\n")  # another program's
        (self.local / "Temp/old.ses").write_text("(session)")
        self.elsewhere = self.root / "elsewhere"
        self.elsewhere.mkdir()
        (self.elsewhere / "big.bin").write_bytes(b"x" * (5 * 2**20))
        link_dir(self.elsewhere, self.local / "KiCad/10.0-20261008-backup/link")
        self.before = sorted(str(p) for p in self.root.rglob("*"))

    def env(self, **kw) -> dict:
        return {"LOCALAPPDATA": str(self.local), "TEMP": str(self.temp), "TMP": str(self.temp), **kw}

    def names(self, found: dict) -> dict:
        return {k: sorted(Path(e["path"]).name for e in v) for k, v in found.items()}

    def test_reports_leftovers_and_deletes_nothing(self):
        found = report.outside_traces(self.env())
        self.assertEqual(self.names(found), {
            "kicad_local": ["10.0-20261008-backup"],  # version folders are KiCad's own
            "freerouting_user_folder": ["freerouting"],
            "temp": ["board.SES", "kai-pdftext-cache", "kicad_migration_20261004", "old.ses"],
            "not_scanned": []})
        sizes = {Path(e["path"]).name: e["size_mb"] for v in found.values() for e in v}
        self.assertEqual(sizes["10.0-20261008-backup"], 3.0)  # the junction to 5 MB elsewhere is not followed
        self.assertEqual(sizes["kai-pdftext-cache"], 1.0)
        self.assertTrue(all(e["modified"] for v in found.values() for e in v))
        self.assertEqual(sorted(str(p) for p in self.root.rglob("*")), self.before)

    def test_temp_inside_the_workbench_is_kais_own(self):
        with mock.patch.object(report, "WORKBENCH", self.root):
            found = report.outside_traces(self.env())
        self.assertEqual(found["temp"], [])

    def test_missing_folders_report_nothing(self):
        empty = self.root / "empty"
        empty.mkdir()
        nothing = {"kicad_local": [], "freerouting_user_folder": [], "temp": [], "not_scanned": []}
        found = report.outside_traces({"LOCALAPPDATA": str(empty), "TEMP": str(self.root / "gone")})
        self.assertEqual(found, nothing)
        self.assertEqual(report.outside_traces({}), nothing)

    def test_folders_reached_through_a_link_are_not_followed(self):
        (self.elsewhere / "trace.ses").write_text("(session)")
        (self.elsewhere / "kicad-backup").mkdir()
        local = self.root / "Local2"
        local.mkdir()
        for at in (local / "KiCad", local / "Temp", self.root / "TempLink"):
            link_dir(self.elsewhere, at)
        found = report.outside_traces({"LOCALAPPDATA": str(local), "TEMP": str(self.root / "TempLink"),
                                       "TMP": str(self.root / "TempLink" / "kicad-backup")})
        self.assertEqual({k: v for k, v in found.items() if k != "not_scanned"},
                         {"kicad_local": [], "freerouting_user_folder": [], "temp": []})
        self.assertEqual(sorted(found["not_scanned"]),
                         sorted(str(p) for p in (local / "KiCad", local / "Temp", self.root / "TempLink",
                                                 self.root / "TempLink" / "kicad-backup")))

    @unittest.skipUnless(os.name == "nt", "8.3 short names are a Windows feature")
    def test_a_short_8_3_temp_path_is_scanned(self):
        import ctypes
        long_dir = self.root / "a long temp folder name"
        long_dir.mkdir()
        (long_dir / "kai-leftover").mkdir()
        buf = ctypes.create_unicode_buffer(1024)
        ctypes.windll.kernel32.GetShortPathNameW(str(long_dir), buf, 1024)
        if not buf.value or os.path.normcase(buf.value) == os.path.normcase(str(long_dir)):
            self.skipTest("this volume makes no 8.3 short names")
        found = report.outside_traces({"TEMP": buf.value})
        self.assertEqual([Path(e["path"]).name for e in found["temp"]], ["kai-leftover"])
        self.assertEqual(found["not_scanned"], [])

    def test_unc_and_relative_folders_are_never_touched(self):
        seen = []

        def spy(fn):
            def wrapper(*a, **k):
                seen.append(str(a[0]) if a else "")
                return fn(*a, **k)
            return wrapper
        unc = "\\\\kai-unc-test.invalid\\share"
        patches = [mock.patch.object(mod, name, spy(getattr(mod, name)))
                   for mod, name in ((os, "stat"), (os, "lstat"), (os, "scandir"), (os, "listdir"),
                                     (os.path, "isdir"), (os.path, "realpath"))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        found = report.outside_traces({"LOCALAPPDATA": unc, "TEMP": unc + "\\t", "TMP": "relative\\tmp"})
        for p in patches:
            p.stop()
        self.assertEqual(found, {"kicad_local": [], "freerouting_user_folder": [], "temp": [], "not_scanned": []})
        self.assertEqual([s for s in seen if "kai-unc-test" in s or s.startswith("relative")], [])


class ArtifactsTest(unittest.TestCase):
    def test_live_and_stale_locks_are_listed_apart(self):
        runs = {"runs_dir": "r", "count": 3, "stale_days": 14, "stale": [], "source_missing": [], "unmanaged": [],
                "runs": [{"name": "a", "size_bytes": 2**20, "lock": {"pid": 1, "live": True}},
                         {"name": "b", "size_bytes": 2**20, "lock": {"pid": 2, "live": False}},
                         {"name": "c", "size_bytes": None, "lock": None}]}
        with mock.patch.object(report, "list_runs", lambda: runs), \
                mock.patch.object(report, "outside_traces", lambda: {}):
            got = report.artifacts()["runs"]
        self.assertEqual((got["locked"], got["stale_locks"], got["size_mb"]), (["a"], ["b"], 2.0))

    def test_sizing_skips_a_file_removed_meanwhile(self):
        from kai import lifecycle
        with tempfile.TemporaryDirectory() as t:
            run = Path(t)
            (run / "kept.bin").write_bytes(b"x" * 10)
            walked = [run / "gone.bin", run / "kept.bin"]  # listed, then removed by another command
            with mock.patch.object(lifecycle, "_walk", lambda d, **kw: iter(walked)):
                size, _ = lifecycle._scan(run)
        self.assertEqual(size, 10)

    def test_sizing_skips_entries_removed_while_listed(self):
        from kai import lifecycle
        from kai import run as runmod
        with tempfile.TemporaryDirectory() as t:
            run = Path(t)
            (run / "scratch" / "strict-drc" / "x").mkdir(parents=True)
            (run / "scratch" / "strict-drc" / "x" / "p.kicad_pcb").write_bytes(b"x" * 7)
            (run / "kept.bin").write_bytes(b"x" * 10)
            (run / "gone.bin").write_bytes(b"x" * 5)
            real = runmod.is_link

            def is_link(p):  # listed by os.walk, then removed (another kai command) before kai looks at it
                if Path(p).name in ("x", "gone.bin"):
                    raise FileNotFoundError(p)
                return real(p)
            with mock.patch.object(runmod, "is_link", is_link):
                size, _ = lifecycle._scan(run)
                with self.assertRaises(FileNotFoundError):  # copies and scans for links stay strict
                    list(runmod._walk(run))
        self.assertEqual(size, 10)

    def test_a_broken_settings_style_fails_doctor(self):
        from kai import profiles
        with mock.patch.object(profiles, "SETTINGS", {"style": {"angle": 30}}), \
                mock.patch.object(sys, "stderr", io.StringIO()) as err:
            self.assertFalse(report._settings_style_valid())
        self.assertIn("kai.settings.json: style must be", err.getvalue())
        for settings in ({}, {"style": {"angle": 90, "fillet_radius_mm": 0.25}}):
            with mock.patch.object(profiles, "SETTINGS", settings):
                self.assertTrue(report._settings_style_valid())


class KiCadConfigAccessTest(unittest.TestCase):
    """An account that may not read the user's KiCad settings (an agent sandbox) stops with a plain message."""

    def test_unreadable_user_kicad_settings_stop_with_the_path_and_the_way_out(self):
        from kai import core
        with tempfile.TemporaryDirectory() as t:
            user = Path(t) / "user"
            user.mkdir()
            (user / "sym-lib-table").write_text("(sym_lib_table)")
            denied = PermissionError(13, "Access is denied", str(user / "sym-lib-table"))
            with mock.patch.object(core, "USER_KICAD_CONFIG", user), \
                    mock.patch.object(core, "KICAD_CONFIG_HOME", Path(t) / "cfg"), \
                    mock.patch.object(core.shutil, "copy2", side_effect=denied), \
                    mock.patch.object(sys, "stderr", io.StringIO()) as err, \
                    self.assertRaises(SystemExit) as stop:
                core.ensure_kicad_config()
        self.assertEqual(stop.exception.code, 2)
        self.assertIn(str(user / "sym-lib-table"), err.getvalue())
        self.assertIn("outside the agent's sandbox", err.getvalue())


if __name__ == "__main__":
    unittest.main()
