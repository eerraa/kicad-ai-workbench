"""Unit tests for kailib.profiles on a synthetic profiles folder (no KiCad needed)."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import profiles  # noqa: E402


class ProfilesTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name, "profiles")
        (self.root / "local").mkdir(parents=True)
        for name, value in (("PROFILES", self.root),  # read by _profile_file and match_profile
                            ("SETTINGS", {})):  # this machine's kai.settings.json may set a default style
            p = mock.patch.object(profiles, name, value)
            p.start()
            self.addCleanup(p.stop)

    def put(self, name, data, local=False):
        path = (self.root / "local" if local else self.root) / f"{name}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def assert_dies(self, fn, *args):
        with mock.patch.object(sys, "stderr", io.StringIO()) as err, self.assertRaises(SystemExit):
            fn(*args)
        return err.getvalue()

    def test_extends_parent_first_child_wins(self):
        self.put("base", {"a": 1, "b": 1, "critical": {"x": 1, "y": 1}, "notes": "base.md", "match": ["*"]})
        self.put("child", {"extends": "base", "b": 2, "critical": {"y": 2}, "notes": "child.md"})
        prof = profiles.load_profile("child")
        self.assertEqual((prof["a"], prof["b"]), (1, 2))
        self.assertEqual(prof["critical"], {"x": 1, "y": 2})
        self.assertEqual(prof["_chain"], ["base", "child"])
        self.assertEqual(prof["_notes"], [str(self.root / "base.md"), str(self.root / "child.md")])
        for key in ("notes", "match", "extends"):
            self.assertNotIn(key, prof)

    def test_local_profile_shadows_shared(self):
        self.put("base", {"a": "shared"})
        self.put("base", {"a": "local"}, local=True)
        self.assertEqual(profiles.load_profile("base")["a"], "local")

    def test_cycle_and_missing_parent(self):
        self.put("a", {"extends": "b"})
        self.put("b", {"extends": "a"})
        self.assertIn("cycle", self.assert_dies(profiles.load_profile, "a"))
        self.put("orphan", {"extends": "nowhere"})
        self.assertIn("not found: nowhere", self.assert_dies(profiles.load_profile, "orphan"))

    def test_name_traversal_refused(self):
        outside = self.root.parent / "evil.json"
        outside.write_text(json.dumps({"design_policy": "frozen"}), encoding="utf-8")
        (self.root / "evil.json").write_text("{}", encoding="utf-8")
        for bad in ("../evil", "..\\evil", "local/../../evil", "a/b", "", ".", "..", "-x.", str(outside)[:-5]):
            with self.subTest(name=bad):
                self.assertIn("profile name must match", self.assert_dies(profiles.load_profile, bad))
        self.put("child", {"extends": "../evil"})
        self.assertIn("profile name must match", self.assert_dies(profiles.load_profile, "child"))
        run_dir = self.root.parent / "run"
        run_dir.mkdir()
        self.assert_dies(profiles.apply_profile, run_dir, {}, "../evil")  # kai profile --set / init --profile
        self.assertFalse((run_dir / "profile-notes.md").exists())

    def test_profile_reached_through_a_junction_refused(self):
        import shutil
        elsewhere = self.root.parent / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "x.json").write_text("{}", encoding="utf-8")
        shutil.rmtree(self.root / "local")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(elsewhere), str(self.root / "local"))
        else:
            os.symlink(elsewhere, self.root / "local", target_is_directory=True)
        self.assertIn("resolves outside", self.assert_dies(profiles.load_profile, "x"))

    def test_notes_must_stay_inside_profiles(self):
        (self.root.parent / "secret.md").write_text("secret", encoding="utf-8")
        for notes in ("../secret.md", str(self.root.parent / "secret.md"), "local/../../secret.md", 7):
            with self.subTest(notes=notes):
                self.put("p", {"notes": notes})
                self.assertIn("notes must be a file inside", self.assert_dies(profiles.load_profile, "p"))
        self.put("ok", {"notes": "../local/../ok.md"}, local=True)  # stays inside profiles/
        self.assertEqual(profiles.load_profile("ok")["_notes"], [str(self.root / "local" / "../local/../ok.md")])

    def test_match_precedence(self):
        self.put("b-shared", {"match": ["kbd-*"]})
        self.put("a-shared", {"match": ["kbd-alpha*"]})
        self.assertEqual(profiles.match_profile("kbd-alpha-main"), "a-shared")  # sorted by file name
        self.put("z-local", {"match": ["kbd-*"]}, local=True)
        self.assertEqual(profiles.match_profile("kbd-alpha-main"), "z-local")  # local before shared
        self.assertEqual(profiles.match_profile("other"), "default")

    def test_style_checked_and_inherited_whole(self):
        self.put("base", {"style": {"angle": 90, "fillet_radius_mm": 0.25}})
        self.put("child", {"extends": "base"})
        self.put("diag", {"extends": "base", "style": {"angle": 45}})
        self.put("off", {"extends": "base", "style": None})
        self.put("bad", {"style": {"angle": 30}})
        self.assertEqual(profiles.load_profile("child")["style"], {"angle": 90, "fillet_radius_mm": 0.25})
        self.assertEqual(profiles.load_profile("diag")["style"], {"angle": 45, "fillet_radius_mm": None})
        self.assertIsNone(profiles.load_profile("off")["style"])
        self.assertIn("style must be", self.assert_dies(profiles.load_profile, "bad"))
        run = mock.Mock(meta={"profile": profiles.load_profile("child")}, path=Path("r"))
        self.assertEqual(profiles.run_style(run)["angle"], 90)
        self.assertIsNone(profiles.run_style(mock.Mock(meta={}, path=Path("r"))))

    def test_assembly_checked_and_merged_list_by_list(self):
        low, high = ({"ref": "C1", "height_mm": h, "basis": "datasheet"} for h in (1, 2))
        self.put("base", {"assembly": {"heights": [low], "plugs": []}})
        self.put("child", {"extends": "base", "assembly": {"heights": [high], "probes": []}})
        self.put("bad", {"assembly": {"heights": [{"ref": "C1", "height_mm": 1}]}})
        self.assertEqual(profiles.load_profile("child")["assembly"], {"heights": [high], "plugs": [], "probes": []})
        self.assertIn("profile 'bad': /assembly/heights/0/basis", self.assert_dies(profiles.load_profile, "bad"))

    def test_assembly_layout_is_a_name_a_child_can_replace_or_remove(self):
        self.put("base", {"assembly_layout": "option A"})
        self.put("same", {"extends": "base"})
        self.put("other", {"extends": "base", "assembly_layout": "option B"})
        self.put("none", {"extends": "base", "assembly_layout": None})
        self.assertEqual([profiles.load_profile(n)["assembly_layout"] for n in ("same", "other", "none")],
                         ["option A", "option B", None])
        for bad in ("", "  ", 1, ["option A"], "two\nlines"):
            self.put("bad", {"assembly_layout": bad})
            self.assertIn("profile 'bad': assembly_layout", self.assert_dies(profiles.load_profile, "bad"))

    def test_settings_style_applies_only_where_no_profile_sets_one(self):
        self.put("plain", {"design_policy": "provisional"})
        self.put("diag", {"extends": "plain", "style": {"angle": 45}})
        self.put("off", {"extends": "plain", "style": None})
        run_dir = self.root.parent / "run"
        run_dir.mkdir()
        got = {}
        with mock.patch.object(profiles, "SETTINGS", {"style": {"angle": 90, "fillet_radius_mm": 0.25}}):
            for name in ("plain", "diag", "off"):
                meta = {}
                profiles.apply_profile(run_dir, meta, name)
                got[name] = profiles.style_info(meta["profile"])
            run = mock.Mock(meta=meta, path=Path("r"))
        self.assertEqual(got, {"plain": {"angle": 90, "fillet_radius_mm": 0.25, "from": "kai.settings.json"},
                               "diag": {"angle": 45, "fillet_radius_mm": None, "from": "profile"},
                               "off": None})
        self.assertIsNone(profiles.run_style(run))  # "off" switched it off
        meta = {}
        profiles.apply_profile(run_dir, meta, "plain")  # no settings style: none
        self.assertIsNone(profiles.style_info(meta["profile"]))
        with mock.patch.object(profiles, "SETTINGS", {"style": {"angle": 30}}):
            self.assertIn("kai.settings.json: style must be",
                          self.assert_dies(profiles.apply_profile, run_dir, {}, "plain"))
            # checked with the profile before a run folder exists (kai start / init, project and library runs)
            self.assertIn("kai.settings.json: style must be", self.assert_dies(profiles.check_profile, "diag"))
        profiles.check_profile("plain")
        self.assertIn("not found", self.assert_dies(profiles.check_profile, "nowhere"))

    def test_apply_profile_merges_notes_in_chain_order(self):
        (self.root / "base.md").write_text("base notes\n", encoding="utf-8")
        (self.root / "local" / "child.md").write_text("  child notes  ", encoding="utf-8")
        self.put("base", {"design_policy": "provisional", "notes": "base.md"})
        self.put("child", {"extends": "base", "notes": "child.md"}, local=True)
        self.put("grandchild", {"extends": "child", "notes": "missing.md"}, local=True)
        run_dir = self.root.parent / "run"
        run_dir.mkdir()
        meta = {}
        prof = profiles.apply_profile(run_dir, meta, "grandchild")
        self.assertEqual(prof["_chain"], ["base", "child", "grandchild"])
        self.assertEqual(meta["profile"]["design_policy"], "provisional")
        self.assertNotIn("_notes", meta["profile"])
        self.assertEqual((run_dir / "profile-notes.md").read_text(encoding="utf-8"),
                         "<!-- profile chain: base -> child -> grandchild -->\n\nbase notes\n\nchild notes\n")

    @unittest.skipUnless(os.name == "nt", "Windows drive-letter absolute path warnings")
    def test_missing_profile_paths_checks_concrete_paths_only(self):
        existing = self.root / "real_dir"
        existing.mkdir()
        missing_a = self.root / "gone-worktree"
        missing_b = self.root / "gone-file.md"
        notes = "\n".join([
            f"<!-- ignore {self.root / 'in-comment'} -->",
            f"- exists: `{existing}`",
            f"- missing backtick: `{missing_a}` and duplicate `{str(missing_a).upper()}\\`",
            f"- missing plain: {missing_b}.",
            r"- template ignored: `<hw>\hardware\<보드>` and `D:\Projects\example-board\…` and `D:\foo\*.kicad_pro`",
            f"- url ignored: file:///{missing_a.as_posix()}",
        ])
        self.assertEqual(profiles.missing_profile_paths(notes), [str(missing_a), str(missing_b)])
        run_dir = self.root.parent / "run-warn"
        run_dir.mkdir()
        (run_dir / "profile-notes.md").write_text(notes, encoding="utf-8")
        self.assertEqual(profiles.profile_notes_warnings(run_dir), [
            f"profile-notes.md references missing path: {missing_a}",
            f"profile-notes.md references missing path: {missing_b}",
        ])


class RepoProfilesStyleTest(unittest.TestCase):
    """Style is opt-in: shared profiles define none; local profiles may declare custom style rules."""

    def test_default_has_no_style(self):
        for name in ("default", "keyboard"):
            self.assertNotIn("style", json.loads((profiles.PROFILES / f"{name}.json").read_text(encoding="utf-8")))

    def test_local_profile_style_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "profiles"
            (pdir / "local").mkdir(parents=True)
            (pdir / "default.json").write_text(json.dumps({"design_policy": "provisional"}), encoding="utf-8")
            (pdir / "local" / "custom-board.json").write_text(
                json.dumps({"extends": "default", "style": {"angle": 45, "fillet_radius_mm": 0.25}}),
                encoding="utf-8",
            )
            with mock.patch.object(profiles, "PROFILES", pdir):
                self.assertEqual(
                    profiles.load_profile("custom-board")["style"],
                    {"angle": 45, "fillet_radius_mm": 0.25},
                )


if __name__ == "__main__":
    unittest.main()
