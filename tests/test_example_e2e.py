"""End-to-end verification of the bundled public KiCad 10 example (`examples/two-resistor/`)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
EXAMPLE_DIR = REPO / "examples" / "two-resistor"
EXAMPLE_PRO = EXAMPLE_DIR / "two_resistor.kicad_pro"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO / "src"))

from kai import core, export as exportmod, lifecycle, project, schematic  # noqa: E402
from kai import run as runmod  # noqa: E402
from test_lifecycle import kai  # noqa: E402

KICAD = core.KICAD_CLI.exists() and core.KICAD_PY.exists()


class BundledExampleTest(unittest.TestCase):
    def test_example_files_and_review_fixture_exist(self):
        for name in ("two_resistor.kicad_pro", "two_resistor.kicad_sch", "two_resistor.kicad_pcb", "README.md"):
            self.assertTrue((EXAMPLE_DIR / name).is_file(), name)
        fixture = json.loads((EXAMPLE_DIR / "review-parts" / "passives.json").read_text(encoding="utf-8"))
        self.assertIsInstance(fixture.get("findings"), list)
        self.assertGreaterEqual(len(fixture["findings"]), 1)

    @unittest.skipUnless(
        KICAD and (core.HAPPY_SCRIPTS / "analyze_schematic.py").is_file(),
        "KiCad 10 and pinned kicad-happy (run `setup.ps1`) are required",
    )
    def test_example_end_to_end_start_to_verified_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "runs"
            archive = root / "archive"
            # Start directly from the bundled examples/ directory (matching README Quickstart)
            # and verify source files stay byte-for-byte untouched throughout verify-source/final/export.
            before_hashes = {
                p.relative_to(EXAMPLE_DIR).as_posix(): core.sha256_file(p)
                for p in EXAMPLE_DIR.rglob("*") if p.is_file()
            }
            pro = EXAMPLE_PRO

            patches = [
                mock.patch.object(core, "DATA_ROOT", root),
                mock.patch.object(core, "RUNS", runs),
                mock.patch.object(core, "ARCHIVE", archive),
                mock.patch.object(runmod, "RUNS", runs),
                mock.patch.object(project, "RUNS", runs),
                mock.patch.object(lifecycle, "RUNS", runs),
                mock.patch.object(lifecycle, "ARCHIVE", archive),
            ]
            for p in patches:
                p.start()
                self.addCleanup(p.stop)
            self.addCleanup(core.set_active_run, None)

            rc, started, err = kai("start", pro, "--name", "ex-e2e")
            self.assertEqual(rc, 0, err)
            run_dir = Path(started["run"])

            rc_vs, vs, err_vs = kai("verify-source", run_dir)
            self.assertEqual(rc_vs, 0, (vs, err_vs))
            self.assertTrue(vs.get("source_acceptable"), vs)

            for cmd in (("erc", run_dir, "--force"), ("netlist", run_dir), ("drc", run_dir)):
                rc, _, err = kai(*cmd)
                self.assertEqual(rc, 0, (cmd, err))

            netlist = core.read_json(run_dir / "reports/netlist-work.parsed.json")
            fixture = core.read_json(EXAMPLE_DIR / "review-parts/passives.json")
            evidence = fixture["findings"][0]["evidence"]
            self.assertEqual({c["ref"]: c["value"] for c in netlist["components"]},
                             {ref: "10k" for ref in evidence["components"]})
            self.assertEqual({n["name"]: {node["ref"] for node in n["nodes"]} for n in netlist["nets"]},
                             {net: set(evidence["components"]) for net in evidence["nets"]})

            rc, _, err = kai("happy", run_dir)
            self.assertEqual(rc, 0, err)
            parts_dir = run_dir / "analysis" / "deep_review.parts"
            parts_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(EXAMPLE_DIR / "review-parts" / "passives.json", parts_dir / "passives.json")
            rc, merged, err = kai("review-merge", run_dir)
            self.assertEqual(rc, 0, (merged, err))
            self.assertEqual(merged.get("source"), "kai review-merge")
            self.assertIsInstance(merged.get("bound_inputs"), dict)

            rc, gate_rec, err = kai("gate", run_dir, "--status", "PASS", "--reason", "example verified end-to-end")
            self.assertEqual(rc, 0, err)
            self.assertEqual(gate_rec["status"], "PASS")

            rc, fin, err = kai("final", run_dir)
            self.assertEqual(rc, 0, (fin, err))
            self.assertEqual(fin["verdict"]["status"], "PASS")

            rc, _, err = kai("report", run_dir)
            self.assertEqual(rc, 0, err)
            self.assertTrue((run_dir / "reports" / "REPORT.md").is_file())

            rc, exp, err = kai("export", run_dir, "jlcpcb", "--label", "ex-rel")
            self.assertEqual(rc, 0, err)
            self.assertEqual(exp["release_status"], exportmod.VERIFIED, exp)
            man = core.read_json(run_dir / "exports" / "ex-rel" / "manifest.json")
            self.assertEqual(man["release_status"], exportmod.VERIFIED)
            self.assertIn("verified_scope", man)

            after_hashes = {
                p.relative_to(EXAMPLE_DIR).as_posix(): core.sha256_file(p)
                for p in EXAMPLE_DIR.rglob("*") if p.is_file()
            }
            self.assertEqual(after_hashes, before_hashes, "bundled examples/ must stay strictly read-only")


if __name__ == "__main__":
    unittest.main()
