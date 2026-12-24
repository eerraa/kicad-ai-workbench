"""Consumer reference scopes and ERC comparisons use synthetic, read-only source designs."""
import json
import re
import unittest
from pathlib import Path
from unittest import mock

from test_library import Base, HAS_KICAD, esc, footprint, kai, symbol, symbol_lib, tree_state
from kai import library


class ConsumerTest(Base):
    def setUp(self):
        super().setUp()
        if not HAS_KICAD:
            p = mock.patch.object(
                library, "load_check",
                lambda run, work, original: {"ran": True, "tool": "mock", "kicad_cli_runs": 0,
                                             "libraries": [], "failed": []},
            )
            p.start()
            self.addCleanup(p.stop)

    def consumer(self, name, *, fp=True, model=True, explicit=False):
        folder = self.root / name
        folder.mkdir()
        pro = folder / f"{name}.kicad_pro"
        pro.write_text(json.dumps({"text_variables": {"MODEL": "${KIPRJMOD}/part.step"}}))
        if not explicit:
            (folder / "sym-lib-table").write_text(
                '(sym_lib_table (lib (name "Shared") (type "KiCad") '
                f'(uri "{esc(str(self.lib / "symbols/Main.kicad_sym"))}")))')
        if fp:
            pretty = folder / "Local.pretty"
            pretty.mkdir()
            (pretty / "X.kicad_mod").write_text(footprint("X"))
            (folder / "fp-lib-table").write_text(
                '(fp_lib_table (lib (name "Local") (type "KiCad") '
                '(uri "${KIPRJMOD}/Local.pretty")))')
        if model:
            (folder / "part.step").write_text("ISO-10303-21;")
        return pro

    def test_resolution_matrix_portability_and_final_share_classification(self):
        a = self.consumer("A")
        b = self.consumer("B", fp=False, model=False)
        c = self.consumer("Explicit", explicit=True)
        run = Path(self.start(self.lib, "--name", "consumers")["run"])
        work = run / "work/Lib"
        (work / "symbols/Main.kicad_sym").write_text(symbol_lib(
            symbol("Good", "TestFP:R_0603"), symbol("Local", "Local:X"),
            symbol("Old", "Missing:X"), symbol("New", "Absent:X")))
        (work / "footprints/TestFP.pretty/R_0603.kicad_mod").write_text(
            footprint("R_0603", ["${MODEL}", "${KIPRJMOD}/missing.step"]))
        before = {p: tree_state(p.parent) for p in (a, b, c)}
        code, out, err = kai("libcheck", run, "--project", c)
        self.assertEqual(code, 1, err)
        r = json.loads((run / "reports/libcheck.json").read_text(encoding="utf-8"))
        refs = r["references"]
        self.assertEqual({p["project"] for p in r["consuming_projects"]}, {str(a), str(b), str(c)})
        local = next(x for x in refs["portability"] if x["ref"] == "Local:X")
        self.assertEqual(local["resolved_projects"], [str(a), str(c)])
        self.assertEqual(local["unresolved_projects"], [str(b)])
        model = next(x for x in refs["portability"] if x["kind"] == "model")
        self.assertEqual(model["resolved_projects"], [str(a), str(c)])
        self.assertEqual(refs["new_unresolved"], 3)  # Old, New, and the model absent in every project
        missing = next(r for r in refs["unresolved"] if r["ref"] == "${KIPRJMOD}/missing.step")
        self.assertFalse(missing["pre_existing"])
        (work / "footprints/TestFP.pretty/R_0603.kicad_mod").write_text(
            footprint("R_0603", ["${MODEL}"]))
        (work / "symbols/Main.kicad_sym").write_text(symbol_lib(
            symbol("B", "Missing:X"), symbol("Local", "Local:X")))
        code, final, err = kai("final", run)
        self.assertEqual((code, final["verdict"]["status"]), (0, "PASS"), err)
        self.assertEqual(final["new_unresolved"], 0)
        self.assertEqual(final["pre_existing_unresolved"], 2)
        self.assertTrue(any("portability" in n for n in final["verdict"]["notes"]))
        for pro, state in before.items():
            self.assertEqual(tree_state(pro.parent), state)

    def test_reference_resolved_in_all_projects_is_not_unresolved(self):
        a, b = self.consumer("A"), self.consumer("B")
        run = Path(self.start(self.lib, "--name", "all")["run"])
        (run / "work/Lib/symbols/Main.kicad_sym").write_text(symbol_lib(symbol("New", "Local:X")))
        code, _, err = kai("libcheck", run)
        self.assertEqual(code, 0, err)
        refs = json.loads((run / "reports/libcheck.json").read_text(encoding="utf-8"))["references"]
        ref = next(r for r in refs["all"] if r["ref"] == "Local:X")
        self.assertEqual(ref["status"], "resolved")
        self.assertEqual(ref["resolved_projects"], [str(a), str(b)])
        self.assertFalse(refs["portability"])

    def test_global_table_kiprjmod_is_the_consuming_project(self):
        a = self.consumer("A", fp=False)
        (a.parent / "Glob.pretty").mkdir()
        (a.parent / "Glob.pretty" / "X.kicad_mod").write_text(footprint("X"))
        a.with_suffix(".kicad_sch").write_text("(kicad_sch (version 20250114))")
        table = self.cfg / "fp-lib-table"
        table.write_text(table.read_text().rstrip()[:-1] + '\t(lib (name "Glob") (type "KiCad") '
                         '(uri "${KIPRJMOD}/Glob.pretty") (options "") (descr ""))\n)\n')
        run = Path(self.start(self.lib, "--name", "global")["run"])
        (run / "work/Lib/symbols/Main.kicad_sym").write_text(symbol_lib(symbol("New", "Glob:X")))
        code, _, err = kai("libcheck", run)
        self.assertEqual(code, 0, err)
        refs = json.loads((run / "reports/libcheck.json").read_text(encoding="utf-8"))["references"]
        ref = next(r for r in refs["all"] if r["ref"] == "Glob:X")
        self.assertEqual((ref["status"], ref["resolved_projects"]), ("resolved", [str(a)]))

        def erc(cmd, **kw):
            if list(cmd)[1:3] == ["sch", "erc"]:
                Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps({"sheets": []}))
            return 0, "ok", "", 0

        with mock.patch("kai.kicli.run_cmd", side_effect=erc):
            code, out, err = kai("libcheck", run, "--erc")
        self.assertEqual(code, 0, err)
        self.assertTrue(out["impact"]["complete"])

    def test_explicit_project_folder_checks_the_selected_file(self):
        folder = self.root / "X"
        folder.mkdir()
        selected = folder / "X.kicad_pro"
        selected.write_text("{}")
        run = Path(self.start(self.lib, "--name", "explicit")["run"])
        real = library.project.target_problem

        def problem(path, what="target"):  # stands in for a file symlink, which needs a privilege on Windows
            return "is a link or junction" if Path(path) == selected else real(path, what)

        with mock.patch.object(library.project, "target_problem", side_effect=problem):
            code, _, err = kai("libcheck", run, "--project", folder)
        self.assertEqual(code, 2, err)
        self.assertIn("is a link or junction", err)

    def test_discovery_skips_backups_and_venvs_in_any_case(self):
        a = self.consumer("A")
        for parent in (".VENV", "backups", "A-BACKUPS"):
            folder = self.root / parent / "P"
            folder.mkdir(parents=True)
            (folder / "P.kicad_pro").write_text("{}")
            (folder / "sym-lib-table").write_text(
                '(sym_lib_table (lib (name "Shared") (type "KiCad") '
                f'(uri "{esc(str(self.lib / "symbols/Main.kicad_sym"))}")))')
        run = Path(self.start(self.lib, "--name", "skip")["run"])
        code, _, err = kai("libcheck", run)
        self.assertIn(code, (0, 1), err)
        r = json.loads((run / "reports/libcheck.json").read_text(encoding="utf-8"))
        self.assertEqual([p["project"] for p in r["consuming_projects"]], [str(a)])

    def test_erc_comparison_snapshots_overlay_and_library_findings(self):
        pro = self.consumer("A")
        child = pro.parent / "child.kicad_sch"
        child.write_text('(kicad_sch (version 20250114))')
        pro.with_suffix(".kicad_sch").write_text(
            '(kicad_sch (version 20250114) (sheet (property "Sheetfile" "child.kicad_sch")))')
        run = Path(self.start(self.lib, "--name", "impact")["run"])
        (run / "work/Lib/symbols/Main.kicad_sym").write_text(symbol_lib(symbol("New", "Local:X")))
        before = tree_state(pro.parent)
        calls = []

        def erc(cmd, **kw):
            if list(cmd)[1:3] != ["sch", "erc"]:
                return 0, "", "", 0
            sch = Path(cmd[-1])
            self.assertTrue(sch.is_relative_to(run / "scratch"))
            sheet_name = re.search(r'\(property "Sheetfile" "([^"]+)"', sch.read_text()).group(1)
            self.assertTrue((sch.parent / sheet_name).is_file())
            rows = library.parse_sexpr((sch.parent / "sym-lib-table").read_text())[0]
            lib = next(c for c in rows if isinstance(c, list) and c[0] == "lib")
            uri = next(c[1] for c in lib[1:] if isinstance(c, list) and c[0] == "uri")
            is_work = "New" in Path(uri).read_text()
            calls.append(is_work)
            findings = [] if is_work else [
                {"type": "lib_symbol_issues", "description": "symbol differs", "items": [{"description": "U1"}]},
                {"type": "footprint_link_issues", "description": "missing footprint", "items": []}]
            report = {"sheets": [{"path": "/", "violations": findings + [
                {"type": "pin_not_connected", "description": "not a library finding"}]}]}
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(report))
            return 0, "ok", "", 0

        with mock.patch("kai.kicli.run_cmd", side_effect=erc):
            code, out, err = kai("libcheck", run, "--erc")
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, [False, True])
        impact = json.loads(Path(out["impact"]["report"]).read_text(encoding="utf-8"))
        row = impact["projects"][0]
        self.assertEqual(row["original"]["by_type"], {"lib_symbol_issues": 1, "footprint_link_issues": 1})
        self.assertEqual(row["work"]["findings"], [])
        self.assertEqual(row["original"]["findings"][0]["items"][0]["description"], "U1")
        self.assertEqual(tree_state(pro.parent), before)

    def test_erc_failure_is_reported_not_a_clean_comparison(self):
        pro = self.consumer("A")
        pro.with_suffix(".kicad_sch").write_text("(kicad_sch)")
        run = Path(self.start(self.lib, "--name", "failed")["run"])
        with mock.patch("kai.kicli.run_cmd", return_value=(124, "", "TIMEOUT", 1)):
            code, out, err = kai("libcheck", run, "--erc")
        self.assertEqual(code, 1, err)
        self.assertFalse(out["impact"]["complete"])
        impact = json.loads(Path(out["impact"]["report"]).read_text(encoding="utf-8"))
        self.assertIn("124", impact["projects"][0]["original"]["error"])

    @unittest.skipUnless(HAS_KICAD, "kicad-cli is not installed")
    def test_real_erc_missing_cached_symbol_is_fixed_by_work_library(self):
        pro = self.consumer("A")
        root_uuid = "11111111-1111-4111-8111-111111111111"
        item_uuid = "22222222-2222-4222-8222-222222222222"
        cached = symbol("New", "Local:X").replace('(symbol "New"', '(symbol "Shared:New"', 1)
        font = "(effects (font (size 1.27 1.27)))"
        pro.with_suffix(".kicad_sch").write_text(
            f'(kicad_sch (version 20250114) (generator "eeschema") (uuid "{root_uuid}") (paper "A4") '
            f'(lib_symbols {cached}) '
            f'(symbol (lib_id "Shared:New") (at 25 25 0) (unit 1) (in_bom yes) (on_board yes) (dnp no) '
            f'(uuid "{item_uuid}") (property "Reference" "R1" (at 25 25 0) {font}) '
            f'(property "Value" "New" (at 25 27 0) {font}) '
            f'(property "Footprint" "Local:X" (at 25 25 0) {font}) '
            f'(instances (project "A" (path "/{root_uuid}" (reference "R1") (unit 1))))))')
        run = Path(self.start(self.lib, "--name", "real-impact")["run"])
        work = run / "work/Lib/symbols/Main.kicad_sym"
        work.write_text(work.read_text().rstrip()[:-1] + symbol("New", "Local:X") + ")\n")
        before = tree_state(pro.parent)
        code, out, err = kai("libcheck", run, "--erc")
        self.assertEqual(code, 0, err)
        impact = json.loads(Path(out["impact"]["report"]).read_text(encoding="utf-8"))
        row = impact["projects"][0]
        self.assertEqual(row["original"]["by_type"], {"lib_symbol_issues": 1})
        self.assertEqual(row["work"]["findings"], [])
        self.assertEqual(tree_state(pro.parent), before)
