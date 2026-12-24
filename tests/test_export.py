"""kai export with the real kicad-cli on copies of KiCad's complex_hierarchy demo: every kind produces files and a
correct manifest; drill and position files share the gerbers' origin; zones are refilled before plotting; labels
are never overwritten; release_status follows the gate, the latest final verdict, the work files that final
checked, later events and the export's own errors."""
import csv
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kicli import DEMO, KICAD, RunBase, journal, junction, kai, snapshot  # noqa: E402
from kai import check_inputs, core, source_apply  # noqa: E402
from kai import export as exportmod  # noqa: E402
from kai.core import read_json, sha256_file, write_json  # noqa: E402
from kai.export import KINDS, STATE_CHANGING, WORK_CHANGING  # noqa: E402
from kai.run import Run  # noqa: E402

BANNER = "*** UNVERIFIED EXPERIMENT"
AUX = [83.5, 138.0]  # the demo's (aux_axis_origin 83.5 138), with (useauxorigin yes)
GND_CLEARANCE = "(clearance 0.508)\n\t\t)\n\t\t(min_thickness 0.254)"  # the demo's GND pour on B.Cu


def strip_fills(text: str) -> str:
    """The board without any stored zone fill."""
    out, i = [], 0
    while (j := text.find("(filled_polygon", i)) >= 0:
        out.append(text[i:j])
        depth, k = 0, j
        while True:
            depth += {"(": 1, ")": -1}.get(text[k], 0)
            if depth == 0:
                break
            k += 1
        i = k + 1
    return "".join(out) + text[i:]


def stale(text: str) -> str:
    """The GND pour's clearance raised, its stored fill kept: the fill no longer matches the zone."""
    assert text.count(GND_CLEARANCE) == 1
    return text.replace(GND_CLEARANCE, GND_CLEARANCE.replace("0.508", "1.5"))


def gerber_extents(path: Path) -> tuple:
    text = path.read_text(encoding="utf-8")
    assert "%MOMM*%" in text, path
    dec = int(re.search(r"%FSLAX\d(\d)Y\d\d\*%", text).group(1))
    pts = [(int(x) / 10 ** dec, int(y) / 10 ** dec)
           for x, y in re.findall(r"X(-?\d+)Y(-?\d+)(?:I-?\d+J-?\d+)?D0[123]\*", text)]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), max(xs), min(ys), max(ys)


def drill_hits(folder: Path) -> list:
    hits = []
    for f in folder.glob("*.drl"):
        text = f.read_text(encoding="utf-8")
        assert "METRIC" in text, f
        hits += [(float(x), float(y)) for x, y in re.findall(r"^(?:G0[01])?X(-?[\d.]+)Y(-?[\d.]+)", text, re.M)]
    return hits


def pos_points(path: Path) -> list:
    with open(path, encoding="utf-8", newline="") as fh:
        return [(float(r["PosX"]), float(r["PosY"])) for r in csv.DictReader(fh)]


def inside(points, ext, tol=0.01) -> list:
    """The points outside the extents."""
    x0, x1, y0, y1 = ext
    return [p for p in points if not (x0 - tol <= p[0] <= x1 + tol and y0 - tol <= p[1] <= y1 + tol)]


def bottom_copper_regions(folder: Path) -> list:
    """The filled regions (G36..G37 blocks) of the bottom copper gerber, in a canonical order."""
    f = next(g for g in folder.glob("*.gbr") if "%TF.FileFunction,Copper,L2,Bot*%" in g.read_text(encoding="utf-8"))
    return sorted(re.findall(r"G36\*\n(.*?)G37\*", f.read_text(encoding="utf-8"), re.S))


@unittest.skipUnless(KICAD, "kicad-cli 10 and its bundled demos are not installed")
class ExportTest(RunBase):
    @classmethod
    def setUpClass(cls):
        rc, so, se, _ = core.run_cmd([core.KICAD_CLI, "version"])
        assert rc == 0, se
        cls.version = so.strip()

    def setUp(self):
        super().setUp()
        self.run_dir = self.demo_run()
        self.name = DEMO.name

    def export(self, kind, label, expect=0, run_dir=None):
        run_dir = run_dir or self.run_dir
        code, data, err = kai("export", run_dir, kind, "--label", label)
        self.assertEqual(code, expect, err)
        return data, err, read_json(run_dir / "exports" / label / "manifest.json")

    def test_every_kind(self):
        work = {p.name: sha256_file(p) for p in self.work.iterdir() if p.is_file() and p.suffix != ".kicad_prl"}
        checks = {
            "gerbers": lambda names: any(n.endswith(".gbr") for n in names) and any(n.endswith(".drl") for n in names)
            and any(n.endswith(".gbrjob") for n in names),
            "pos": lambda names: names == [f"{self.name}-pos.csv"],
            "bom": lambda names: names == [f"{self.name}-bom.csv"],
            "sch-pdf": lambda names: names == [f"{self.name}-schematic.pdf"],
            "pcb-pdf": lambda names: names == [f"{self.name}-pcb.pdf"],
            "step": lambda names: names == [f"{self.name}.step"],
            "jlcpcb": lambda names: (
                f"{self.name}-jlcpcb-gerbers.zip" in names
                and f"{self.name}-jlcpcb-bom.csv" in names
                and f"{self.name}-jlcpcb-cpl.csv" in names
                and any(n.startswith("gerbers/") and n.endswith(".gbr") for n in names)
                and any(n.startswith("gerbers/") and n.endswith(".drl") for n in names)
            ),
        }
        heads = {".csv": (b"Ref", b'"Ref', b"Comment,", b"Designator,"), ".pdf": b"%PDF",
                 ".step": b"ISO-10303-21", ".gbr": b"%TF", ".drl": b"M48", ".zip": b"PK\x03\x04"}
        for kind in KINDS:
            with self.subTest(kind=kind):
                data, err, m = self.export(kind, f"x-{kind}")
                out = self.run_dir / "exports" / f"x-{kind}"
                self.assertEqual((data["ok"], data["export"]), (True, str(out)))
                self.assertEqual((m["kind"], m["label"], m["ok"], m["errors"]), (kind, f"x-{kind}", True, []))
                self.assertEqual(m["kicad_cli_version"], self.version)
                expected_cmds = 4 if kind == "jlcpcb" else (2 if kind == "gerbers" else 1)
                self.assertEqual(len(m["commands"]), expected_cmds)
                for c in m["commands"]:
                    self.assertEqual((c["args"][0], c["rc"]), (str(core.KICAD_CLI), 0))
                    self.assertIn(c["args"][-1], c["command_line"])
                args = [c["args"][1:] for c in m["commands"]]
                if kind == "gerbers":
                    self.assertEqual([a[:3] for a in args], [["pcb", "export", "gerbers"], ["pcb", "export", "drill"]])
                    self.assertIn("--board-plot-params", args[0])
                    self.assertIn("--check-zones", args[0])
                    self.assertEqual(args[1][args[1].index("--drill-origin") + 1], "plot")
                if kind == "jlcpcb":
                    self.assertEqual([a[:3] for a in args], [
                        ["pcb", "export", "gerbers"], ["pcb", "export", "drill"],
                        ["pcb", "export", "pos"], ["sch", "export", "netlist"],
                    ])
                    self.assertEqual(args[1][args[1].index("--drill-origin") + 1], "plot")
                    self.assertIn("--use-drill-file-origin", args[2])
                if kind == "pcb-pdf":
                    self.assertIn("--check-zones", args[0])
                if kind == "pos":
                    self.assertIn("--use-drill-file-origin", args[0])
                if kind in ("gerbers", "pos", "jlcpcb"):
                    self.assertEqual((m["origin"]["used"], m["origin"]["use_aux_origin"],
                                      m["origin"]["aux_axis_origin"]), ("drill/place file origin", True, AUX))
                else:
                    self.assertIsNone(m["origin"])
                on_disk = sorted(p.relative_to(out).as_posix() for p in out.rglob("*")
                                 if p.is_file() and p.name != "manifest.json")
                self.assertEqual([o["path"] for o in m["outputs"]], on_disk)
                self.assertTrue(checks[kind](on_disk), on_disk)
                for o in m["outputs"]:
                    f = out / o["path"]
                    self.assertEqual((o["sha256"], o["size"]), (sha256_file(f), f.stat().st_size))
                    if f.suffix in heads:
                        with open(f, "rb") as fh:
                            self.assertTrue(fh.read(64).lstrip().startswith(heads[f.suffix]), f)
                wf, rel = m["work_files"], self.name
                self.assertEqual(wf["pcb"], {"path": f"{rel}/{self.name}.kicad_pcb",
                                             "sha256": work[f"{self.name}.kicad_pcb"]})
                self.assertEqual(wf["pro"], {"path": f"{rel}/{self.name}.kicad_pro",
                                             "sha256": work[f"{self.name}.kicad_pro"]})
                self.assertEqual(wf["dru"], {"path": f"{rel}/{self.name}.kicad_dru", "sha256": None})
                self.assertEqual(wf["schematic_sheets"],
                                 [{"path": f"{rel}/{n}", "sha256": work[n]}
                                  for n in (f"{self.name}.kicad_sch", "ampli_ht.kicad_sch")])
                self.assertEqual(wf["outside_work"], [])
                self.assertEqual((m["gate"]["status"], m["final_verdict"]), ("UNSET", None))
                self.assertEqual(m["release_status"], "UNVERIFIED EXPERIMENT")
                self.assertIn(BANNER, err)
                ev = journal(self.run_dir)[-1]
                self.assertEqual((ev["event"], ev["kind"], ev["label"], ev["ok"]), ("export", kind, f"x-{kind}", True))
        for name, sha in work.items():
            self.assertEqual(sha256_file(self.work / name), sha, name)

    def test_coordinates_match_the_gerbers(self):
        """Drill hits and part positions lie inside the gerber board outline, with and without the aux origin."""
        no_aux = self.demo_run("noaux", lambda t: t.replace("(useauxorigin yes)", "(useauxorigin no)"))
        for run_dir, used in ((self.run_dir, "drill/place file origin"), (no_aux, "absolute")):
            with self.subTest(origin=used):
                _d, _e, g = self.export("gerbers", "g", run_dir=run_dir)
                _d, _e, p = self.export("pos", "p", run_dir=run_dir)
                self.assertEqual((g["origin"]["used"], p["origin"]["used"]), (used, used))
                ext = gerber_extents(next((run_dir / "exports" / "g").glob("*-Edge_Cuts.gbr")))
                hits, parts = drill_hits(run_dir / "exports" / "g"), pos_points(run_dir / "exports" / "p" /
                                                                                 f"{self.name}-pos.csv")
                self.assertGreater(len(hits), 100)
                self.assertGreater(len(parts), 20)
                self.assertEqual(inside(hits, ext), [])
                self.assertEqual(inside(parts, ext), [])
        # the check discriminates: absolute drill coordinates on the aux-origin board miss the gerber outline
        code, _o, err = kai("cli", self.run_dir, "pcb", "export", "drill", "-o", "../../scratch/abs/", f"{self.name}.kicad_pcb")
        self.assertEqual(code, 0, err)
        ext = gerber_extents(next((self.run_dir / "exports" / "g").glob("*-Edge_Cuts.gbr")))
        self.assertEqual(len(inside(drill_hits(self.run_dir / "scratch" / "abs"), ext)),
                         len(drill_hits(self.run_dir / "scratch" / "abs")))

    def test_zone_fills_are_refilled(self):
        """Stored fills (stale or missing) are not what is plotted: the exports show the refilled copper."""
        runs = {"stale": self.demo_run("stale", stale), "missing": self.demo_run("missing", lambda t: strip_fills(stale(t)))}
        exported, stored = {}, {}
        for case, run_dir in runs.items():
            pcb = run_dir / "work" / self.name / f"{self.name}.kicad_pcb"
            before = sha256_file(pcb)
            _d, _e, m = self.export("gerbers", "g", run_dir=run_dir)
            self.assertTrue(m["ok"], m["errors"])
            self.assertEqual(sha256_file(pcb), before)  # the refill is not saved
            exported[case] = bottom_copper_regions(run_dir / "exports" / "g")
            code, _o, err = kai("cli", run_dir, "pcb", "export", "gerbers", "--board-plot-params",
                                "-o", "../../scratch/stored/", f"{self.name}.kicad_pcb")
            self.assertEqual(code, 0, err)
            stored[case] = bottom_copper_regions(run_dir / "scratch" / "stored")
        self.assertEqual(stored["missing"], [])
        self.assertTrue(exported["missing"])
        self.assertNotEqual(exported["stale"], stored["stale"])
        self.assertEqual(exported["stale"], exported["missing"])  # both are the fill of the current zone

    def test_label_never_overwritten(self):
        self.export("pos", "keep")
        before = snapshot(self.root)
        code, _data, err = kai("export", self.run_dir, "bom", "--label", "keep")
        self.assertEqual(code, 2)
        self.assertIn("never overwrites", err)
        code, _data, err = kai("export", self.run_dir, "pos", "--label", "KEEP")  # same folder on Windows
        self.assertEqual(code, 2 if os.name == "nt" else 0, err)
        if os.name == "nt":
            self.assertEqual(snapshot(self.root), before)
        for bad in ("../x", "a/b", "CON", ".x", "", "x:s"):
            with self.subTest(label=bad):
                snap = snapshot(self.root)
                code, _data, err = kai("export", self.run_dir, "pos", "--label", bad)
                self.assertEqual(code, 2, err)
                self.assertEqual(snapshot(self.root), snap)

    @unittest.skipUnless(os.name == "nt", "junctions are a Windows feature")
    def test_exports_junction_refused(self):
        junction(self.outside, self.run_dir / "exports")
        before = snapshot(self.root)
        code, _data, err = kai("export", self.run_dir, "pos", "--label", "j")
        self.assertEqual(code, 2)
        self.assertIn("exports/ is a link or junction", err)  # refused when the run is resolved (run.layout_errors)
        self.assertEqual((snapshot(self.root), list(self.outside.iterdir())), (before, []))

    def final(self, verdict, record=True):
        """What `kai final` records: reports/final.json with the verdict and the work files it checked, and a
        journaled final event."""
        run = Run(self.run_dir)
        res = {"at": core.now(), "gate": run.meta["gate"], "verdict": {"status": verdict, "reasons": [], "notes": []}}
        if record:
            res["work_files"] = exportmod.work_files(run)
            res["source_apply_work_files"] = source_apply.work_snapshot(run)
            res["external_libraries"] = check_inputs.external_libraries(run)
        write_json(run.reports / "final.json", res)
        run.journal("final", gate=run.meta["gate"]["status"], verdict=verdict)

    def status(self, label):
        _data, err, m = self.export("pos", label)
        self.assertEqual(BANNER in err, m["release_status"] != "VERIFIED", err)
        return m["release_status"], m["release_reasons"]

    def assert_unverified(self, label, *needles):
        st, why = self.status(label)
        self.assertEqual(st, "UNVERIFIED EXPERIMENT")
        for n in needles:
            self.assertTrue(any(n in w for w in why), (n, why))
        return why

    def test_release_status(self):
        self.assert_unverified("r-unset", "schematic gate is UNSET, not PASS", "kai final has not been run")
        self.final("PASS")  # final PASS, gate still UNSET
        self.assertEqual(self.status("r-final-no-gate"), ("UNVERIFIED EXPERIMENT",
                                                          ["schematic gate is UNSET, not PASS"]))
        write_json(self.run_dir / "reports" / "erc-work.json", {"by_severity": {}})
        write_json(self.run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        write_json(self.run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(self.run_dir)),
            "verified": 0, "quarantined": [],
        })
        code, _data, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "reviewed")
        self.assertEqual(code, 0, err)
        self.assert_unverified("r-gate-after-final", "changed after the latest final (gate)")
        self.final("PASS")
        self.assertEqual(self.status("r-pass"), ("VERIFIED", []))
        m = read_json(self.run_dir / "exports" / "r-pass" / "manifest.json")
        self.assertIn("verified_scope", m)
        self.assertIn("proves", m["verified_scope"])
        self.assertIn("does_not_prove", m["verified_scope"])
        self.assertEqual((m["gate"]["status"], m["gate"]["reason"], m["final_verdict"]["status"]),
                         ("PASS", "reviewed", "PASS"))
        library = self.run_dir / "work" / Run(self.run_dir).meta["project_rel_dir"] / "own.pretty/R.kicad_mod"
        core.write_text(library, "(footprint R)")
        self.assert_unverified("r-library", "drawing sheets of work/ differ from those the latest final checked")
        library.unlink()
        library.parent.rmdir()
        with mock.patch.object(check_inputs, "external_libraries", return_value={"fp:S": {"path": "C:/s", "sha256": "0"}}):
            self.assertEqual(self.status("r-stock"), ("VERIFIED", []))  # shared libraries are only noted
        notes = read_json(self.run_dir / "exports" / "r-stock" / "manifest.json")["release_notes"]
        self.assertIn("fp:S", notes[0])
        code, _o, err = kai("cli", self.run_dir, "version")  # a cli call that changed nothing
        self.assertEqual(code, 0, err)
        self.assertEqual(self.status("r-after-cli"), ("VERIFIED", []))

        for n, event in enumerate((*WORK_CHANGING, *STATE_CHANGING)):
            with self.subTest(event=event):
                Run(self.run_dir).journal(event)
                why = self.assert_unverified(f"r-after-{n}", f"changed after the latest final ({event})")
                self.assertEqual(len(why), 1, why)
                self.final("PASS")
                self.assertEqual(self.status(f"r-refinal-{n}"), ("VERIFIED", []))
        Run(self.run_dir).journal("cli", project_files_changed=[f"work/{self.name}/{self.name}.kicad_pro"])
        self.assert_unverified("r-cli-changed", "changed after the latest final (cli)")
        self.final("PASS")

        # direct edits of any work file after the final (workflow step 7 edits work/ directly)
        edits = {f"{self.name}/ampli_ht.kicad_sch": lambda p: p.write_text(p.read_text(encoding="utf-8") + "\n",
                                                                            encoding="utf-8"),
                 f"{self.name}/{self.name}.kicad_sch": lambda p: p.write_text(p.read_text(encoding="utf-8") + "\n",
                                                                              encoding="utf-8"),
                 f"{self.name}/{self.name}.kicad_pro": lambda p: p.write_text(p.read_text(encoding="utf-8") + "\n",
                                                                              encoding="utf-8"),
                 f"{self.name}/{self.name}.kicad_dru": lambda p: p.write_text("(version 1)\n", encoding="utf-8")}
        for n, (rel, change) in enumerate(edits.items()):
            with self.subTest(file=rel):
                change(self.run_dir / "work" / rel)
                is_sch = rel.endswith(".kicad_sch")
                expected = [f"work files differ from those the latest final checked ({rel})"]
                if is_sch:
                    expected.append("schematic gate PASS invalidated")
                why = self.assert_unverified(f"r-edit-{n}", *expected)
                self.assertEqual(len(why), 2 if is_sch else 1, why)
                if is_sch:
                    # Re-running final alone is NOT enough after a schematic edit: hash-bound PASS gate stays invalidated.
                    self.final("PASS")
                    self.assert_unverified(f"r-edit-still-inv-{n}", "schematic gate PASS invalidated")
                    # Re-recording PASS with stale review evidence is also refused until review-merge refreshes provenance.
                    code_stale, _d, _err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "stale")
                    self.assertEqual(code_stale, 2)
                    write_json(self.run_dir / "reports" / "deep-review-summary.json", {
                        "source": "kai review-merge",
                        "bound_inputs": exportmod.review_bound_inputs(Run(self.run_dir)),
                        "verified": 0, "quarantined": [],
                    })
                    code, _d, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "re-reviewed")
                    self.assertEqual(code, 0, err)
                self.final("PASS")
                self.assertEqual(self.status(f"r-edit-refinal-{n}"), ("VERIFIED", []))

        self.final("PASS", record=False)  # a final.json from before kai recorded the work files
        self.assert_unverified("r-no-record", "records no work-file hashes")
        self.final("FAIL")
        self.assert_unverified("r-fail", "latest final verdict is FAIL")
        self.final("PASS")
        self.assertEqual(self.status("r-pass-again")[0], "VERIFIED")

        # a step that fails makes the export unverified even when everything else is verified
        real = exportmod.execute
        with mock.patch.object(exportmod, "execute", lambda *a, **k: real(*a, **k) | {"rc": 3}):
            code, _d, err = kai("export", self.run_dir, "pos", "--label", "r-step-error")
        self.assertEqual(code, 3, err)
        m = read_json(self.run_dir / "exports" / "r-step-error" / "manifest.json")
        self.assertEqual((m["ok"], m["release_status"]), (False, "UNVERIFIED EXPERIMENT"))
        self.assertIn("the export had errors: kicad-cli exited 3", m["release_reasons"][-1])
        self.assertIn(BANNER, err)

        pcb = self.work / f"{self.name}.kicad_pcb"
        with open(pcb, "a", encoding="utf-8") as fh:
            fh.write("\n")  # an edit outside kai
        self.assert_unverified("r-outside", f"work files differ from those the latest final checked "
                                            f"({self.name}/{self.name}.kicad_pcb)", "changed outside kai")

    def test_sheet_outside_work_is_unverified(self):
        outside_sheet = self.outside / "ampli_ht.kicad_sch"
        outside_sheet.write_bytes((self.work / "ampli_ht.kicad_sch").read_bytes())
        root = self.work / f"{self.name}.kicad_sch"
        text = root.read_text(encoding="utf-8")
        self.assertIn('"ampli_ht.kicad_sch"', text)
        root.write_text(text.replace('"ampli_ht.kicad_sch"', '"' + outside_sheet.as_posix() + '"'), encoding="utf-8")
        wf = exportmod.work_files(Run(self.run_dir))
        self.assertEqual(wf["outside_work"], [str(outside_sheet)])
        self.assertEqual([s["sha256"] for s in wf["schematic_sheets"] if s["path"] == str(outside_sheet)], [None])
        self.assert_unverified("r-outside-sheet", "resolve outside work/")

    def test_real_final_records_the_work_files(self):
        code, _data, err = kai("final", self.run_dir)
        self.assertIn(code, (0, 1), err)
        final = read_json(self.run_dir / "reports" / "final.json")
        self.assertEqual(final["work_files"], exportmod.work_files(Run(self.run_dir)))
        why = self.status("after-final")[1]  # final's own kicad-cli runs changed none of the hashed files
        self.assertFalse([w for w in why if "differ" in w or "records no" in w or "changed after" in w], why)


if __name__ == "__main__":
    unittest.main()
