"""Diagnostic comparison on synthetic staged revisions. No approvals or board writes."""
from unittest import mock, skipUnless

from test_lifecycle import Base, kai
from test_pcb_drc_diff import report, entry
from kai import core, edit
from kai.run import Run


def facts(distance):
    return {"tracks": [], "vias": [], "zones": [], "nets": ["VDD"], "footprints": [
        {"ref": ref, "pads": [{"id": ref + "-uuid", "number": "1", "pos": [x, 0], "net": "VDD"}]}
        for ref, x in [("U1", 0), ("C1", distance)]]}


def prepare(case):
    case.run = Run(case.new_run())
    for label in ("A", "B"):
        edit.edit_prepare(case.run, label)
        (case.run.path / f"scratch/edit/{label}/p/p.kicad_pcb").write_text(label)


class Explain(Base):
    def setUp(self):
        super().setUp()
        prepare(self)

    def test_shorter_copy_with_new_identity_is_excluded_and_missing_return_is_visible(self):
        def read_facts(pcb, out):
            return facts({"A": 1.6, "B": 2.1}.get(pcb.read_text(), 3.8))

        def write_drc(pcb, out, label, **kw):
            core.write_json(out / f"drc-{label}.raw.json",
                            report([entry("courtyards_overlap", "error", [2 if pcb.read_text() == "A" else 1])]))

        def check(run, out, *, cand_pcb, **kw):
            self.assertTrue(kw["strict"])
            write_drc(cand_pcb, out, "candidate")
            core.write_json(out / "strict-drc-candidate.raw.json", report())
            return {"blocking": [], "regressions": [], "route_findings": [], "board_findings": [],
                    "diagnostics": {"route_policy": {"checked": False}}, "strict": {"enabled": True}}
        work = self.run.project_files()["pcb"]
        before = work.read_bytes()
        with mock.patch("kai.comparison.board_facts", side_effect=read_facts), \
                mock.patch("kai.comparison.run_drc", side_effect=write_drc), \
                mock.patch("kai.comparison.strict_drc", side_effect=lambda r, root, pcb, tag, out, **kw:
                           core.write_json(out / f"strict-drc-{tag}.raw.json", report())), \
                mock.patch("kai.comparison.acceptance_gate", side_effect=check):
            rc, result, err = kai("compare", self.run.path, "--explain", "--edit", "A", "--edit", "B",
                                  "--pads", "U1.1", "C1.1", "--no-overlay")
        self.assertEqual(rc, 0, err)
        a, b = result["alternatives"]
        self.assertEqual(a["state"], "blocked")
        self.assertEqual(a["drc_added"], 1)
        self.assertEqual(b["state"], "needs_review")
        self.assertIn("ground_returns", b["unverified"])
        self.assertEqual(b["pad_distance_mm"], 2.1)
        self.assertEqual(result["baseline"]["pad_distance_mm"], 3.8)
        self.assertEqual(work.read_bytes(), before)
        self.assertFalse(self.run.meta["accepted"])
        self.assertEqual(core.sha256_file(self.run.path / b["detail"]["path"]), b["detail"]["sha256"])

    def test_missing_or_ambiguous_pads_never_report_zero(self):
        from kai.comparison import pad_distance
        f = facts(1.6)
        f["footprints"][0]["pads"] *= 2
        for pair in (("U1.1", "C1.1"), ("X1.1", "C1.1")):
            self.assertIsNone(pad_distance(f, pair))

    def test_equal_length_move_and_removed_via_are_not_invisible(self):
        from kai.comparison import affected_objects
        before, after = facts(3.8), facts(2.1)
        for f, y in ((before, 0), (after, 1)):
            f["tracks"] = [{"id": "t", "net": "USB", "start": [0, y], "end": [1, y]}]
        before["vias"] = [{"id": "v", "net": "GND", "pos": [0, 0]}]
        self.assertEqual(affected_objects(before, after), {"USB": ["t"], "VDD": ["C1-uuid"], "GND": ["v"]})

    def test_refuses_ambiguous_candidate_and_implicit_mutations(self):
        for name in ("001-a", "001-b"):
            (self.run.path / "candidates" / name).mkdir(parents=True)
        self.assertEqual(kai("compare", self.run.path, "001", "--explain")[0], 2)
        self.assertEqual(kai("compare", self.run.path, "--edit", "A")[0], 2)
        self.assertFalse((self.run.reports / "comparison.json").exists())


def board(tracks, nets=("A", "B"), clearance=0.2):
    """Two 2-pad nets; `clearance` is the net class value KiCad reports, taken from the project file."""
    pads = [{"id": f"pad{i}", "number": str(i), "pos": [10 * (i % 2), 5 * (i // 2)], "net": net,
             "netclass_clearance": clearance} for i, net in enumerate([nets[0], nets[0], nets[1], nets[1]])]
    return {"footprints": [{"ref": "U1", "pads": pads}], "zones": [], "nets": ["A", "B"],
            "tracks": [{"id": f"t{i}", "net": net, "layer": "F.Cu", "width": 0.1, "start": [0, 0], "end": [length, 0],
                        "length": length} for i, (net, length) in enumerate(tracks)],
            "vias": [{"id": "v", "net": "A", "pos": [0, 0]}] if len(tracks) > 2 else []}


class Context(Base):
    """A copy whose project files differ from work: measured, named by class, never ranked."""
    BOARDS = {"work": board([("A", 12.0), ("B", 10.0), ("A", 1.0)]),
              "short": board([("A", 10.0), ("B", 10.0)], clearance=0.3),
              "swapped": board([("A", 10.0), ("B", 10.0)], nets=("A", "C"))}

    def setUp(self):
        super().setUp()
        self.run = Run(self.new_run())
        self.work = self.run.project_files()
        self.work["pcb"].write_text("work")
        self.work["pro"].write_text(self.pro_text(0.2))
        edit.edit_prepare(self.run, "A")
        self.copy = self.run.path / "scratch/edit/A/p"
        (self.copy / "p.kicad_pcb").write_text("short")

    @staticmethod
    def pro_text(clearance):
        return core.json.dumps({"board": {"design_settings": {"rules": {"min_clearance": clearance}}},
                                "net_settings": {"classes": [{"name": "Default", "track_width": 0.2}]}})

    def compare(self, *args, read=None):
        def drc(pcb, out, label, **kw):
            core.write_json(out / f"drc-{label}.raw.json", report())
        gate = mock.Mock(side_effect=AssertionError("no check may run in another context"))
        with mock.patch("kai.comparison.board_facts",
                        side_effect=read or (lambda pcb, out: self.BOARDS[pcb.read_text()])), \
                mock.patch("kai.comparison.run_drc", side_effect=drc), \
                mock.patch("kai.comparison.strict_drc", side_effect=lambda r, root, pcb, tag, out, **kw:
                           core.write_json(out / f"strict-drc-{tag}.raw.json", report())), \
                mock.patch("kai.comparison.acceptance_gate", gate), \
                mock.patch.object(Run, "work_pcb_unjournaled", lambda run: False):
            rc, result, err = kai("compare", self.run.path, "--explain", "--edit", "A", "--no-overlay", *args)
        self.assertEqual(rc, 1, err)
        row, = result["alternatives"]
        self.assertEqual(row["state"], "incomplete")
        for field in ("totals", "delta", "drc_added", "strict_drc_added", "coverage", "same_drc_identities"):
            self.assertNotIn(field, row)
        self.assertIn("edit:A", [e["key"] for e in result["ranking"]["excluded"]])
        self.assertFalse(any("edit:A" in g["entries"] for g in result["ranking"]["groups"]))
        self.assertFalse(result["ranking"]["shared_measurements"])
        return row

    def inputs(self, row):
        return {e["input"]: (e["class"], e["read_by"]) for e in row["context"]["inputs"]}

    def test_changed_rules_show_geometry_and_withhold_class_fields(self):
        (self.copy / "p.kicad_pro").write_text(self.pro_text(0.25))
        row = self.compare("--pads", "U1.0", "U1.1")
        self.assertEqual(row["reasons"], ["different project context: p/p.kicad_pro"])
        self.assertEqual(self.inputs(row), {"p/p.kicad_pro": ("project_settings", ["drc", "erc", "netlist"])})
        self.assertTrue(any("min_clearance" in c for c in row["context"]["rules"]["changed"]))
        self.assertFalse(row["context"]["rules"]["relaxed"])
        self.assertEqual(row["context"]["rules"]["other_sections"], [])
        self.assertIsNone(row["context"]["logical"])  # one schematic
        got = row["context_measurements"]
        self.assertEqual((got["totals"]["track_length"], got["delta"]),
                         (20.0, {"track_length": -3.0, "vias": -1, "segments": -1}))
        self.assertEqual(got["changed_nets"], ["A"])  # B differs only in its net class clearance
        self.assertEqual(got["pad_distance_mm"], 10.0)
        self.assertTrue({"drc", "netclass", "width"} <= set(got["not_comparable"]))
        nets = core.read_json(self.run.path / row["detail"]["path"])["nets"]
        self.assertEqual((nets["A"]["before"]["length"], nets["A"]["after"]["length"]), (13.0, 10.0))
        self.assertFalse({"netclass", "min_width"} & (nets["A"]["before"].keys() | nets["A"]["after"].keys()))

    def test_settings_that_the_rule_comparison_does_not_cover_are_named_without_values(self):
        data = core.json.loads(self.pro_text(0.2))
        data["board"]["layer_pairs"] = [1]
        data.update(meta={"filename": "x", "version": 3}, text_variables={"REV": "secret-value"})
        (self.copy / "p.kicad_pro").write_text(core.json.dumps(data))
        rules = self.compare()["context"]["rules"]
        self.assertEqual(rules["other_sections"], ["board.layer_pairs", "meta.filename", "text_variables"])
        self.assertFalse(rules["relaxed"] or rules["errors"])
        self.assertNotIn("secret-value", core.json.dumps(rules))

    def test_relaxed_and_unreadable_rules_are_named(self):
        (self.copy / "p.kicad_pro").write_text(self.pro_text(0.1))
        self.assertTrue(any("min_clearance" in c for c in self.compare()["context"]["rules"]["relaxed"]))
        (self.copy / "p.kicad_pro").write_text("{")
        row = self.compare()
        self.assertIn("project settings", [e["input"] for e in row["context"]["unread"]])
        self.assertTrue(row["context"]["rules"]["errors"])
        self.assertIsNone(row["context"]["rules"]["other_sections"])
        self.assertIn("p/p.kicad_pro", self.inputs(row))
        self.assertEqual(row["context_measurements"]["totals"]["track_length"], 20.0)

    def test_nets_whose_pads_changed_have_no_per_net_comparison(self):
        (self.copy / "p.kicad_sch").write_text("(kicad_sch (changed))")
        (self.copy / "p.kicad_pcb").write_text("swapped")
        with mock.patch.object(core, "run_cmd", self.netlist):
            row = self.compare("--pads", "U1.0", "U1.2")
        self.assertEqual(row["context"]["logical"], {
            "status": "evaluated", "components_added": [], "components_removed": [], "components_changed": {},
            "pins_reconnected": {"U1.2": {"old": "B", "new": "A"}}})
        got = row["context_measurements"]
        self.assertEqual(got["nets_without_comparison"], ["B", "C"])
        self.assertEqual([m["pad"] for m in got["pads_on_another_net"]], ["U1.2", "U1.3"])
        self.assertIsNone(got["pad_distance_mm"])
        self.assertIsNone(row["context"]["rules"])
        nets = core.read_json(self.run.path / row["detail"]["path"])["nets"]
        self.assertEqual(set(nets), {"A"})
        self.assertEqual(nets["A"]["after"]["netclass"], "Default")  # one .kicad_pro: class fields compare

    @staticmethod
    def netlist(cmd, **kw):
        """kicad-cli's netlist of a schematic: pin 2 moves from net B to net A in the changed copy."""
        nets = {"A": "012", "B": "3"} if "changed" in cmd[-1].read_text() else {"A": "01", "B": "23"}
        found = "".join(f"<net name='{name}'>" + "".join(f"<node ref='U1' pin='{p}'/>" for p in pins) + "</net>"
                        for name, pins in nets.items())
        core.write_text(cmd[cmd.index("--output") + 1],
                        f"<export><components><comp ref='U1'/></components><nets>{found}</nets></export>")
        return 0, "", "", 0.1

    def test_schematics_that_cannot_be_compared_are_not_shown_as_equal(self):
        (self.copy / "p.kicad_sch").write_text("(kicad_sch (changed))")
        with mock.patch.object(core, "run_cmd", return_value=(3, "", "load failed", 0.1)):
            logical = self.compare()["context"]["logical"]
        self.assertEqual(logical["status"], "not_evaluated")
        self.assertIn("load failed", logical["reason"])
        (self.copy / "p.kicad_sch").unlink()
        self.assertIn("missing", self.compare()["context"]["logical"]["reason"])

    def test_every_file_is_listed_by_class_and_none_is_exempt(self):
        for i in range(10):
            (self.copy / f"note{i}.xyz").write_text("x")
        (self.copy / "plot.pdf").write_text("x")
        found = self.inputs(self.compare())
        self.assertEqual(len(found), 11)
        self.assertEqual(found["p/note9.xyz"], ("unclassified", []))
        self.assertEqual(found["p/plot.pdf"], ("probably_derived", []))

    def test_a_copy_changed_while_it_was_measured_has_no_numbers(self):
        (self.copy / "p.kicad_dru").write_text("(version 1)")

        def read(pcb, out):
            text = pcb.read_text()
            if text == "short":
                (self.copy / "p.kicad_dru").write_text("(version 1) ")
            return self.BOARDS[text]
        row = self.compare(read=read)
        self.assertIn("STALE", row["reasons"][0])
        self.assertNotIn("context_measurements", row)

    def test_a_board_that_cannot_be_measured_keeps_the_named_context(self):
        (self.copy / "p.kicad_dru").write_text("(version 1)")

        def read(pcb, out):
            return self.BOARDS["work"] if pcb.read_text() == "work" else core.die("facts failed")
        row = self.compare(read=read)
        self.assertIsNone(row["context_measurements"])
        self.assertEqual(self.inputs(row), {"p/p.kicad_dru": ("custom_rules", ["drc"])})
        self.assertIn("board not measured", row["reasons"][1])


@skipUnless(core.KICAD_CLI.is_file() and core.KICAD_PY.is_file(), "KiCad 10 required")
class PublicExample(Base):
    def test_shorter_distance_with_disconnected_pad(self):
        rc, ctx, err = kai("start", core.WORKBENCH / "examples/two-resistor/two_resistor.kicad_pro",
                           "--name", "example", "--profile", "default")
        self.assertEqual(rc, 0, err)
        run = Run(ctx["run"])
        before = core.sha256_file(run.project_files()["pcb"])
        root = edit.edit_prepare(run, "moved")
        board = edit._edit_root(run, "moved") / run.meta["project_rel_dir"] / "two_resistor.kicad_pcb"
        board.write_text(board.read_text(encoding="utf8").replace("(at 20 10 0.0)", "(at 16 10 0.0)"),
                         encoding="utf8")
        rc, info, err = kai("compare", run.path, "--explain", "--edit", "moved", "--pads", "R1.1", "R2.1")
        self.assertEqual(rc, 0, (info, err))
        alt, = info["alternatives"]
        self.assertEqual(alt["pad_distance_mm"], 6.0)
        self.assertEqual(alt["state"], "blocked")
        self.assertTrue(alt["overlay"]["complete"], alt["overlay"]["errors"])
        self.assertEqual({"before", "after", "overlay"},
                         {file["view"] for file in alt["overlay"]["files"] if file["format"] == "svg"})
        self.assertFalse(info["ranking"]["groups"])
        self.assertEqual(core.sha256_file(run.project_files()["pcb"]), before)

    def test_a_net_class_change_alone_changes_no_net(self):
        rc, ctx, err = kai("start", core.WORKBENCH / "examples/two-resistor/two_resistor.kicad_pro",
                           "--name", "example", "--profile", "default")
        self.assertEqual(rc, 0, err)
        run = Run(ctx["run"])
        edit.edit_prepare(run, "rules")
        pro = edit._edit_root(run, "rules") / run.meta["project_rel_dir"] / "two_resistor.kicad_pro"
        data = core.read_json(pro)
        data["net_settings"] = {"classes": [{"name": "Default", "clearance": 0.37, "track_width": 0.5}],
                                "meta": {"version": 4}}
        core.write_json(pro, data)
        rc, info, err = kai("compare", run.path, "--explain", "--edit", "rules")
        self.assertEqual(rc, 1, (info, err))
        alt, = info["alternatives"]
        folder = (run.path / alt["detail"]["path"]).parent
        clearances = [{pad["netclass_clearance"] for fp in core.read_json(f)["footprints"] for pad in fp["pads"]}
                      for f in (folder.parent / "facts.json", folder / "facts.json")]
        self.assertNotEqual(*clearances)
        self.assertEqual(alt["context_measurements"]["changed_nets"], [])
        self.assertEqual(alt["context_measurements"]["delta"], {"track_length": 0, "vias": 0, "segments": 0})
