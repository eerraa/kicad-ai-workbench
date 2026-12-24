"""The input manifest of each check: what makes its result stale, what does not, and what kai could not read."""
import argparse
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import board, check_inputs, core, guidance, library, routing, schematic  # noqa: E402
from kai.run import Run  # noqa: E402
from test_acceptance import Captured, temp_run  # noqa: E402

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "two-resistor"
KICAD = core.KICAD_CLI.exists() and core.KICAD_PY.exists()

SCH = ('(kicad_sch (lib_symbols) (symbol (lib_id "S:R") (property "Footprint" "F:R1"))'
       ' (sheet (property "Sheetfile" "sub/c.kicad_sch")))')
PCB = '(kicad_pcb (footprint "F:R1" (layer "F.Cu")) (footprint "G:X"))'


def table(kind, **rows):
    return f"({kind}_lib_table " + " ".join(
        f'(lib (name "{n}")(type "KiCad")(uri "{u}"))' for n, u in rows.items()) + ")"


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = temp_run(self, {
            "work/proj/p.kicad_pcb": PCB, "work/proj/p.kicad_sch": SCH, "work/proj/sub/c.kicad_sch": "(kicad_sch)",
            "work/proj/p.kicad_pro": json.dumps({"pcbnew": {"page_layout_descr_file": "${KIPRJMOD}/sheet.kicad_wks"}}),
            "work/proj/p.kicad_dru": "(version 1)", "work/proj/sheet.kicad_wks": "(kicad_wks)",
            "work/proj/fp-lib-table": table("fp", F="${KIPRJMOD}/../lib/F.pretty"),
            "work/proj/sym-lib-table": table("sym", S="${KIPRJMOD}/../lib/S.kicad_sym"),
            "work/lib/F.pretty/R1.kicad_mod": "(footprint R1)", "work/lib/F.pretty/N.kicad_mod": "(footprint N)",
            "work/lib/S.kicad_sym": "(kicad_symbol_lib)", "work/proj/notes.pdf": "pdf"},
            {"copied_dirs": ["proj", "lib"], "tools": {"kicad-cli": "10.0.7"}})
        self.cfg = self.dir.parent / "user-config"
        self.stock = self.dir.parent / "stock"
        for rel, text in {"G.pretty/X.kicad_mod": "(footprint X)", "Other.pretty/Y.kicad_mod": "(footprint Y)"}.items():
            core.write_text(self.stock / rel, text)
        self.global_table(G=self.stock / "G.pretty", Other=self.stock / "Other.pretty")
        p = mock.patch.object(library, "USER_CONFIG", self.cfg)
        p.start()
        self.addCleanup(p.stop)
        self.run_ = Run(self.dir)

    def global_table(self, **rows):
        core.write_text(self.cfg / "fp-lib-table", table("fp", **{k: Path(v).as_posix() for k, v in rows.items()}))

    def digests(self):
        return {op: check_inputs.digest(check_inputs.run_manifest(self.run_, op)) for op in check_inputs.OPERATIONS}


class ManifestTest(Case):
    def test_each_change_makes_exactly_the_checks_that_read_it_stale(self):
        work = self.dir / "work"
        drc, erc, net = "drc", "erc", "netlist"
        for path, text, expected in (
                (work / "proj/p.kicad_pcb", PCB + " ", {drc}),
                (work / "proj/p.kicad_dru", "(version 1) ", {drc}),
                (work / "proj/sheet.kicad_wks", "(kicad_wks x)", {drc}),
                (work / "proj/p.kicad_pro", (work / "proj/p.kicad_pro").read_text() + " ", {drc, erc, net}),
                (work / "proj/p.kicad_sch", SCH + " ", {drc, erc, net}),
                (work / "proj/sub/c.kicad_sch", "(kicad_sch x)", {drc, erc, net}),
                (work / "proj/fp-lib-table", table("fp", F="${KIPRJMOD}/../lib/F.pretty") + " ", {drc, erc}),
                (work / "proj/sym-lib-table", table("sym", S="${KIPRJMOD}/../lib/S.kicad_sym") + " ", {erc}),
                (work / "lib/F.pretty/R1.kicad_mod", "(footprint R1 changed)", {drc, erc}),
                (work / "lib/F.pretty/N.kicad_mod", "(malformed", {drc, erc}),  # KiCad then rejects the whole library
                (work / "lib/S.kicad_sym", "(kicad_symbol_lib x)", {erc}),
                (self.stock / "G.pretty/X.kicad_mod", "(footprint X changed)", {drc}),  # used by the board only
                (self.stock / "Other.pretty/Y.kicad_mod", "(footprint Y changed)", set()),  # used by nobody
                (work / "proj/notes.pdf", "other", set())):
            with self.subTest(path.name):
                before = self.digests()
                path.write_text(text, encoding="utf-8")
                after = self.digests()
                self.assertEqual({op for op in after if after[op] != before[op]}, expected)

    def test_every_check_is_bound_to_the_kicad_installed_now(self):
        cli = self.dir.parent / "bin/kicad-cli.exe"
        core.write_text(cli, "build 1")
        with mock.patch.object(check_inputs, "KICAD_CLI", cli):
            before = self.digests()
            self.run_.meta["tools"] = {"java": "another"}  # recorded when the run was created: no input of a check
            os.utime(cli, (1, 1))  # the same build, installed or restored at another time
            self.assertEqual(self.digests(), before)
            core.write_text(cli, "build 2")
            updated = self.digests()
            cli.unlink()
            missing = self.digests()
        for op in check_inputs.OPERATIONS:
            self.assertEqual(len({before[op], updated[op], missing[op]}), 3, op)

    def test_global_rows_count_only_when_used(self):
        before = self.digests()
        self.global_table(G=self.stock / "G.pretty", Other=self.stock / "Other.pretty", New=self.stock / "New.pretty")
        self.assertEqual(self.digests(), before)
        self.global_table(G=self.stock / "Other.pretty")
        self.assertNotEqual(self.digests()["drc"], before["drc"])

    def test_missing_and_moved_files_are_not_the_same_as_present_ones(self):
        sheet, seen = self.dir / "work/proj/sub/c.kicad_sch", []
        seen.append(self.digests()["netlist"])
        text = sheet.read_text()
        sheet.write_text("")
        seen.append(self.digests()["netlist"])
        sheet.unlink()
        seen.append(self.digests()["netlist"])
        self.assertIsNone(check_inputs.run_manifest(self.run_, "drc")["files"]["proj/sub/c.kicad_sch"])
        (self.dir / "work/proj/c.kicad_sch").write_text(text)  # same name and content, the reference is still broken
        seen.append(self.digests()["netlist"])
        self.assertEqual(len(set(seen)), 4)
        before = self.digests()
        shutil.rmtree(self.dir / "work/lib/F.pretty")
        after = self.digests()
        self.assertEqual({op for op in after if after[op] != before[op]}, {"drc", "erc"})

    def test_what_kai_does_not_read_is_reported_and_never_opened(self):
        core.write_text(self.dir / "work/proj/fp-lib-table", '(fp_lib_table (lib (name "F")(type "KiCad")'
                        '(uri "//kai-unc-test.invalid/share/F.pretty"))(lib (name "G")(type "Eagle")(uri "C:/x.lbr")))')
        with mock.patch.dict(os.environ, {"KAI_TEST_PRIVATE": "secret-value"}):
            core.write_text(self.dir / "work/proj/sym-lib-table", table("sym", S="${KAI_TEST_PRIVATE}/S.kicad_sym"))
            m = {op: check_inputs.run_manifest(self.run_, op) for op in check_inputs.OPERATIONS}
        self.assertEqual({e["input"] for e in m["drc"]["unbound"]}, {"fp:F", "fp:G"})
        self.assertEqual({e["input"] for e in m["erc"]["unbound"]}, {"fp:F", "sym:S"})
        self.assertNotIn("secret-value", json.dumps(m))
        self.assertFalse(check_inputs.same_inputs(m["drc"], {**m["drc"], "unbound": []}))

    def test_folder_symbol_libraries_nested_tables_and_simulation_models_are_read(self):
        proj = self.dir / "work/proj"
        core.write_text(self.dir / "work/lib/D.kicad_symdir/R.kicad_sym", "(kicad_symbol_lib)")
        core.write_text(proj / "sym-lib-table", table("sym", S="${KIPRJMOD}/../lib/D.kicad_symdir"))
        core.write_text(proj / "fp-lib-table", '(fp_lib_table (lib (name "T")(type "Table")(uri "${KIPRJMOD}/more")))')
        core.write_text(proj / "more", table("fp", F="${KIPRJMOD}/../lib/F.pretty"))
        core.write_text(proj / "p.kicad_sch", SCH.replace('(property "Foot', '(property "Sim.Library" "m.lib") (property "Foot'))
        core.write_text(proj / "m.lib", ".subckt x")
        for path, expected in ((self.dir / "work/lib/D.kicad_symdir/R.kicad_sym", {"erc"}), (proj / "m.lib", {"erc"}),
                               (proj / "more", {"drc", "erc"})):
            before = self.digests()
            path.write_text(path.read_text() + " ")
            after = self.digests()
            self.assertEqual({op for op in after if after[op] != before[op]}, expected, path.name)
        self.assertEqual(check_inputs.run_manifest(self.run_, "erc")["unbound"], [])
        (proj / "m.lib").write_text(".include other.lib")
        self.assertEqual([e["input"] for e in check_inputs.run_manifest(self.run_, "erc")["unbound"]],
                         ["simulation model m.lib"])

    def test_copies_of_one_tree_have_the_same_inputs_until_a_library_differs(self):
        copy = self.dir / "scratch/copy"
        shutil.copytree(self.dir / "work", copy)
        same = lambda: check_inputs.same_inputs(  # noqa: E731
            check_inputs.run_manifest(self.run_, "drc"), check_inputs.manifest(self.run_, "drc", copy))
        self.assertTrue(same())
        (copy / "lib/F.pretty/R1.kicad_mod").write_text("(footprint R1 changed)")
        self.assertFalse(same())


class DifferencesTest(Case):
    def test_differing_inputs_are_named_by_class(self):
        copy = self.dir / "scratch" / "copy"
        shutil.copytree(self.dir / "work", copy)
        work = check_inputs.run_manifest(self.run_, "drc")
        self.assertEqual(check_inputs.differences(work, check_inputs.manifest(self.run_, "drc", copy)), [])
        (copy / "proj/p.kicad_dru").unlink()
        core.write_text(copy / "proj/sub/c.kicad_sch", "(kicad_sch (x))")
        core.write_text(copy / "lib/F.pretty/N.kicad_mod", "(footprint N2)")
        found = check_inputs.differences(work, check_inputs.manifest(self.run_, "drc", copy))
        self.assertEqual({d["input"]: d["class"] for d in found},
                         {"proj/p.kicad_dru": "custom_rules", "proj/sub/c.kicad_sch": "schematic", "fp:F": "library"})
        self.assertIsNone(found[0]["after"])

    def test_classes(self):
        for name, expected in {"p/fp-lib-table": "library_table", "l/F.pretty/R.kicad_mod": "library_content",
                               "l/S.kicad_sym": "library_content", "p/BOM.json": "probably_derived",
                               "p/bombay.json": "unclassified", "C:\\x\\A.KICAD_WKS": "drawing_sheet"}.items():
            self.assertEqual(check_inputs.input_class(name), expected, name)


class ResultStateTest(Case):
    """`kai compare` marks a stored candidate evaluation whose inputs are no longer those of work."""

    def setUp(self):
        super().setUp()
        self.work = self.run_.project_files()["pcb"]
        self.tree = self.dir / "candidates/001-grid-x/project"
        shutil.copytree(self.dir / "work", self.tree)
        self.pcb = self.tree / "proj/p.kicad_pcb"
        source = core.sha256_file(self.work)
        core.write_text(self.pcb, PCB + " ")
        self.cand = {"id": "001-grid-x", "source_pcb_sha256": source}
        with mock.patch.multiple(routing, board_facts=lambda *a: {}, integrity=lambda *a: {"ok": True, "issues": []},
                                 run_drc=lambda *a: dict.fromkeys(
                                     ("by_severity", "by_type", "unconnected_count", "parity_count")),
                                 compute_metrics=lambda *a: {"totals": {}, "netclass_width_violations": []}):
            self.cand["evaluation"] = routing.evaluate_candidate(
                self.run_, self.pcb.parents[2], self.pcb, self.pcb.with_suffix(".kicad_pro"), {}, set(), set())

    def state(self):
        return routing._result_state(self.run_, self.cand, self.pcb, check_inputs.run_manifest(self.run_, "drc"))

    def test_current_until_work_changes(self):
        self.assertEqual(self.state(), ("current", []))
        core.write_text(self.dir / "work/proj/notes.pdf", "no check reads this")
        self.assertEqual(self.state()[0], "current")
        core.write_text(self.dir / "work/proj/p.kicad_dru", "(version 1) (rule x)")
        self.assertEqual(self.state(), ("historical", ["custom_rules proj/p.kicad_dru differs from work now"]))

    def test_another_source_board_is_historical(self):
        core.write_text(self.work, PCB + "  ")
        self.assertEqual(self.state(), ("historical", ["routed from another board than work has now"]))

    def test_a_changed_copy_is_stale(self):
        core.write_text(self.pcb, PCB + "   ")
        self.assertEqual(self.state()[0], "stale")

    def test_what_cannot_be_proven_is_unknown(self):
        for change in ({"source_pcb_sha256": None}, {"evaluation": {"drc": {}}}):
            kept = dict(self.cand)
            self.cand.update(change)
            self.assertEqual(self.state()[0], "unknown")
            self.cand = kept
        self.global_table(Other=self.stock / "Other.pretty")
        self.assertNotEqual(self.state()[0], "current")
        self.pcb.unlink()
        self.assertEqual(self.state()[0], "unknown")

    def test_no_evaluation_has_no_state(self):
        self.cand.pop("evaluation")
        self.assertEqual(self.state(), (None, []))


class DrcFreshnessTest(Case):
    """A finished work DRC stays current through later baselines, and only through those."""

    def setUp(self):
        super().setUp()
        self.clock, self.result = 1.0, {"violations": [], "unconnected_items": [], "schematic_parity": []}
        self.during = lambda: None

        def run_cmd(cmd, **kw):
            Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(dict(self.result, date=self.clock)))
            self.clock += 0.4
            self.during()
            return 0, "", "", self.clock
        facts = {"nets": [], "tracks": [], "vias": [], "footprints": [], "zones": [], "schema": board.FACTS_SCHEMA}
        for target, name, stub in ((board, "run_cmd", run_cmd),
                                   (routing, "board_facts", lambda pcb, out: core.write_json(out, facts) or facts)):
            p = mock.patch.object(target, name, stub)
            p.start()
            self.addCleanup(p.stop)

    def drc(self):
        with mock.patch.object(sys, "stdout", Captured()):
            self.assertEqual(board.cmd_drc(argparse.Namespace(run=str(self.dir), target="work", limit=5)), 0)

    def stale(self):
        found = guidance._checks(self.run_, {"pcb": {"sha256": "x"}}, None)
        return "check.drc" in [c["operation"] for c in found]

    def test_a_cold_or_warm_baseline_leaves_the_result_current(self):
        self.drc()
        before = (self.dir / "reports/drc-work.json").read_bytes()
        for _ in ("cold", "warm"):
            routing.baseline_record(self.run_)
            self.assertFalse(self.stale())
        self.assertEqual((self.dir / "reports/drc-work.json").read_bytes(), before)

    def test_tampered_missing_or_interrupted_evidence_is_stale(self):
        reports = self.dir / "reports"
        for name in ("drc-work.json", "drc-work.raw.json", "drc-work.inputs.json"):
            for damage in (lambda p: p.write_text("{}"), lambda p: p.write_text("{"), Path.unlink):
                with self.subTest(name):
                    self.drc()
                    self.assertFalse(self.stale())
                    damage(reports / name)
                    self.assertTrue(self.stale())
        self.drc()
        with mock.patch.object(board, "write_json", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.drc()  # killed between KiCad's report and the summary
        self.assertTrue(self.stale())

    def test_a_kicad_update_makes_the_result_and_the_baseline_stale(self):
        cli = self.dir.parent / "bin/kicad-cli.exe"
        core.write_text(cli, "build 1")
        with mock.patch.object(check_inputs, "KICAD_CLI", cli):
            self.drc()
            first = routing.baseline_record(self.run_)
            self.assertFalse(self.stale())
            core.write_text(cli, "build 2")
            self.assertTrue(self.stale())
            self.assertNotEqual(routing.baseline_record(self.run_)["key"], first["key"])
            self.drc()
            self.assertFalse(self.stale())

    def test_the_drc_behind_a_baseline_is_reused_only_while_nothing_changed(self):
        rec = routing.baseline_record(self.run_)
        raw = routing.baseline_dir(self.run_, "work") / "drc-work.raw.json"
        with mock.patch.object(routing, "completed_drc_report", side_effect=lambda path, rc: (path, rc)):
            self.assertEqual(routing.baseline_drc(self.run_, rec), (raw, 0))
            unread = {**routing.run_manifest(self.run_, "drc", "work"), "unbound": [{"input": "fp:R", "reason": "UNC"}]}
            with mock.patch.object(routing, "run_manifest", return_value=unread):  # a change there would go unseen
                self.assertIsNone(routing.baseline_drc(self.run_, {**rec, "key": routing._baseline_key(unread, "work")}))
            self.assertIsNone(routing.baseline_drc(self.run_, {**rec, "key": None}))  # its inputs changed meanwhile
            kept = raw.read_bytes()
            raw.write_bytes(kept + b" ")
            self.assertIsNone(routing.baseline_drc(self.run_, rec))
            raw.write_bytes(kept)
            self.assertEqual(routing.baseline_drc(self.run_, rec), (raw, 0))
            board = self.run_.project_files("work")["pcb"]
            board.write_bytes(board.read_bytes() + b" ")
            self.assertIsNone(routing.baseline_drc(self.run_, rec))

    def test_a_truncated_baseline_record_is_made_again(self):
        first = routing.baseline_record(self.run_)
        path = self.dir / "reports/baseline-work.json"
        path.write_text(path.read_text()[:-20])
        self.assertEqual(routing.baseline_record(self.run_)["key"], first["key"])
        self.assertEqual(core.read_json(path)["key"], first["key"])

    def test_an_input_changed_while_drc_ran_is_not_bound(self):
        self.during = lambda: (self.dir / "work/lib/F.pretty/R1.kicad_mod").write_text(f"(footprint R1 {self.clock})")
        with mock.patch.object(sys, "stderr", Captured()) as err:
            self.drc()
        self.assertIn("changed while the check ran", err.getvalue())
        self.assertTrue(self.stale())

    def test_a_binding_of_an_older_layout_asks_once(self):
        self.drc()
        core.write_json(self.dir / "reports/drc-work.inputs.json", {"work_files": {}, "sha256": "0" * 64})
        self.assertTrue(self.stale())
        self.drc()
        self.assertFalse(self.stale())

    def test_the_baseline_reads_its_own_board_after_other_commands_saw_another(self):
        pcb = self.dir / "work/proj/p.kicad_pcb"
        first = routing.baseline_record(self.run_)
        self.result["violations"] = [{"type": "clearance", "severity": "error", "items": [], "description": "x"}]
        pcb.write_text(PCB + " ")
        self.drc()
        core.write_json(self.dir / "reports/facts-work.json", {"other": "board"})
        pcb.write_text(PCB)
        self.assertEqual(routing.baseline_record(self.run_), first)
        folder = routing.baseline_dir(self.run_)
        self.assertEqual(core.read_json(folder / "drc-work.json")["by_severity"], {})
        self.assertIn("tracks", core.read_json(folder / "facts-work.json"))
        core.write_json(folder / "facts-work.json", {"other": "board"})  # damaged evidence is made again
        routing.baseline_record(self.run_)
        self.assertIn("tracks", core.read_json(folder / "facts-work.json"))


class PrivateConfigTest(unittest.TestCase):
    def test_tables_follow_content_and_variables_follow_the_user(self):
        with tempfile.TemporaryDirectory() as t:
            user, home = Path(t) / "user", Path(t) / "cfg"
            private = home / core.KICAD_SETTINGS_VERSION
            core.write_text(user / "fp-lib-table", "(new)")
            core.write_json(user / "kicad_common.json", {"environment": {"vars": {"LIB": "one"}}})
            with mock.patch.object(core, "USER_KICAD_CONFIG", user), mock.patch.object(core, "KICAD_CONFIG_HOME", home):
                core.ensure_kicad_config()
                core.write_json(private / "kicad_common.json",
                                {"environment": {"vars": {"LIB": "one"}}, "system": {"kicad": "own"}})
                core.write_text(user / "fp-lib-table", "(old)")
                os.utime(user / "fp-lib-table", (1, 1))  # restored from a backup: older than the private copy
                core.write_json(user / "kicad_common.json", {"environment": {"vars": {"LIB": "two"}}})
                core.ensure_kicad_config()
                self.assertEqual((private / "fp-lib-table").read_text(), "(old)")
                (user / "fp-lib-table").unlink()  # KiCad must not keep a library the manifest calls absent
                core.ensure_kicad_config()
            self.assertFalse((private / "fp-lib-table").exists())
            self.assertEqual(core.read_json(private / "kicad_common.json"),
                             {"environment": {"vars": {"LIB": "two"}}, "system": {"kicad": "own"}})


class UnreadableProjectTest(Case):
    def test_a_project_file_that_is_not_json_is_unbound_and_stops_no_check(self):
        pro = self.dir / "work/proj/p.kicad_pro"
        good = pro.read_bytes()
        for bad in (b"\xef\xbb\xbf" + good, b'{"board": {,}', b"", b"\xff\xfe", b"[" * 100000):
            with self.subTest(bad=bad[:12]):
                pro.write_bytes(bad)
                for op in ("drc", "erc"):
                    m = check_inputs.run_manifest(self.run_, op)
                    self.assertIn("project settings", [e["input"] for e in m["unbound"]])
                    self.assertEqual(m["files"]["proj/p.kicad_pro"], core.sha256_file(pro))
        pro.write_bytes(good)
        self.assertNotIn("project settings",
                         [e["input"] for e in check_inputs.run_manifest(self.run_, "drc")["unbound"]])


@unittest.skipUnless(KICAD, "KiCad 10 is not installed")
class KicadLibraryEffectTest(unittest.TestCase):
    def test_a_changed_library_footprint_changes_both_kicad_drc_and_the_manifest(self):
        run_dir = temp_run(self, {}, {"project_rel_dir": "proj", "project_name": "two_resistor"})
        proj = run_dir / "work/proj"
        shutil.copytree(EXAMPLE, proj)
        text = (proj / "two_resistor.kicad_pcb").read_text(encoding="utf-8")
        nick, name = check_inputs._BOARD_FOOTPRINT.search(text).group(1).split(":")
        stock = core.KICAD_CLI.parent.parent / "share/kicad/footprints" / f"{nick}.pretty" / f"{name}.kicad_mod"
        local = proj / "own.pretty" / stock.name
        local.parent.mkdir()
        shutil.copyfile(stock, local)
        core.write_text(proj / "fp-lib-table", table("fp", **{nick: "${KIPRJMOD}/own.pretty"}))
        run = Run(run_dir)

        def look(label):
            found = board.run_drc(proj / "two_resistor.kicad_pcb", run_dir / "reports", label)["by_type"]
            return ({k: n for k, n in found.items() if "lib_footprint" in k},
                    check_inputs.digest(check_inputs.run_manifest(run, "drc")))
        before = look("a")
        (local.parent / "neighbour.kicad_mod").write_text("(malformed")
        after = look("b")
        self.assertNotEqual(before[0], after[0])
        self.assertNotEqual(before[1], after[1])

    def test_strict_erc_raises_what_kicad_ignores_by_default(self):
        run_dir = temp_run(self, {}, {"project_rel_dir": "proj", "project_name": "two_resistor",
                                      "copied_dirs": ["proj"]})
        shutil.copytree(EXAMPLE, run_dir / "work/proj")
        sch = run_dir / "work/proj/two_resistor.kicad_sch"
        text = sch.read_text(encoding="utf-8")
        self.assertIn('(global_label "', text)
        sch.write_text(text.replace('(global_label "', '(global_label "TYPO_', 1), encoding="utf-8", newline="\n")
        plain, strict = (schematic.run_erc(Run(run_dir), strict=s) for s in (False, True))
        self.assertEqual(sorted(plain["ignored_checks"]), sorted(schematic.ERC_IGNORED_BY_DEFAULT))
        self.assertEqual((strict["ignored_checks"], strict["strict_raised_rules"]),
                         ([], sorted(schematic.ERC_IGNORED_BY_DEFAULT)))
        self.assertNotIn("single_global_label", plain["by_type"])
        self.assertIn("single_global_label", " ".join(strict["by_type"]))


if __name__ == "__main__":
    unittest.main()
