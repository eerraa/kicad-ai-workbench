"""Non-destructive, ownership-checked host integration tests (`kai integrate`)."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from kai import integrate  # noqa: E402


class IntegrateOwnershipAndDefaultsTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.wb = self.root / "wb"
        shutil.copytree(REPO / "skills" / "kicad-verify-route", self.wb / "skills" / "kicad-verify-route")

    def test_skill_install_junctions_ssot_detects_drift_and_force_replaces_dir(self):
        # Clean home without global junctions: exists=True, matches_cli=None (no drift).
        st_before = integrate.skill_status(self.wb, home=self.home)
        self.assertTrue(st_before["exists"])
        self.assertIsNone(st_before["matches_cli"])

        res = integrate.integrate_skill(self.wb, home=self.home)
        self.assertEqual(Path(res["source"]), self.wb / "skills" / "kicad-verify-route")
        self.assertTrue(Path(res["skill_md"]).is_file())
        st_after = integrate.skill_status(self.wb, home=self.home)
        self.assertTrue(st_after["matches_cli"])
        self.assertEqual(st_after["mismatched_hosts"], [])
        for link in res["links"]:
            self.assertTrue((Path(link) / "SKILL.md").is_file())
            self.assertTrue((Path(link) / "references" / "runs.md").is_file())
            self.assertTrue((Path(link) / "references" / "library.md").is_file())

        # A second checkout with edited SKILL.md must be refused without --force and report drift.
        other_wb = self.root / "wb-other"
        shutil.copytree(self.wb / "skills", other_wb / "skills")
        (other_wb / "skills" / "kicad-verify-route" / "SKILL.md").write_text("---\nname: kicad-verify-route\ndescription: other\n---\n", encoding="utf-8")
        st_other = integrate.skill_status(other_wb, home=self.home)
        self.assertFalse(st_other["matches_cli"])
        self.assertEqual(sorted(st_other["mismatched_hosts"]), ["agents", "claude"])
        with self.assertRaisesRegex(ValueError, "already points to another location"):
            integrate.integrate_skill(other_wb, home=self.home)

        un = integrate.uninstall_skill(self.wb, home=self.home)
        self.assertEqual(len(un["removed"]), 2)
        self.assertIsNone(integrate.skill_status(self.wb, home=self.home)["matches_cli"])

        # Non-empty real folder at skill destination is refused without --force, cleanly replaced with --force.
        real_dir = self.home / ".agents" / "skills" / "kicad-verify-route"
        real_dir.mkdir(parents=True)
        (real_dir / "SKILL.md").write_text("old copy", encoding="utf-8")
        st_copy = integrate.skill_status(self.wb, home=self.home)
        self.assertFalse(st_copy["matches_cli"])
        self.assertEqual(st_copy["mismatched_hosts"], ["agents"])
        with self.assertRaisesRegex(ValueError, "exists as a real folder"):
            integrate.integrate_skill(self.wb, home=self.home)
        res_f = integrate.integrate_skill(self.wb, home=self.home, force=True)
        self.assertTrue((real_dir / "references" / "runs.md").is_file())
        self.assertEqual(len(res_f["links"]), 2)
        self.assertTrue(integrate.skill_status(self.wb, home=self.home)["matches_cli"])

    def test_status_reports_skill_links(self):
        before = integrate.integration_status(self.wb, home=self.home)
        self.assertEqual(before["hosts"], {"skill": {"agents": None, "claude": None}})
        self.assertEqual(list(self.home.iterdir()), [])
        integrate.integrate_skill(self.wb, home=self.home)
        after = integrate.integration_status(self.wb, home=self.home)
        for target in after["hosts"]["skill"].values():
            self.assertEqual(Path(target), integrate.skill_source_dir(self.wb))
