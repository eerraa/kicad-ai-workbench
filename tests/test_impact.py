"""What a shared library change reaches: consumer projects and other runs, on synthetic libraries and projects."""
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from test_library import Base, esc, footprint, kai, symbol, symbol_lib, tree_state
from test_lifecycle import junction
from kai import core, lifecycle, project


def schematic(*symbols):
    """A saved schematic: cached library symbols first, then one placed symbol per (lib_id, footprint)."""
    cached = "".join(f'(symbol "{s}" (property "Footprint" "{f}"))' for s, f in dict(symbols).items())
    placed = "".join(f'(symbol (lib_id "{s}") (property "Footprint" "{f}" (at 0 0 0)))' for s, f in symbols)
    return f'(kicad_sch (version 20250114) (generator "eeschema") (lib_symbols {cached}) {placed})'


def board(*footprints):
    return '(kicad_pcb (version 20241229) ' + "".join(f'(footprint "{f}" (layer "F.Cu"))' for f in footprints) + ")"


class ImpactTest(Base):
    def consumer(self, name, *, sch=None, pcb=None, table=None):
        folder = self.root / name
        folder.mkdir()
        (folder / f"{name}.kicad_pro").write_text("{}")
        if sch:
            (folder / f"{name}.kicad_sch").write_text(sch)
        if pcb:
            (folder / f"{name}.kicad_pcb").write_text(pcb)
        if table:
            (folder / "sym-lib-table").write_text(f'(sym_lib_table (lib (name "{table}") (type "KiCad") '
                                                  f'(uri "{esc(str(self.lib / "symbols/Main.kicad_sym"))}")))')
        return str(folder / f"{name}.kicad_pro")

    def library_run(self, name) -> Path:
        return Path(self.start(self.lib, "--new", "--name", name)["run"])

    def edit(self, run, *, symbols=None, extra=""):
        work = run / "work/Lib"
        (work / "symbols/Main.kicad_sym").write_text(symbols or symbol_lib(
            symbol("A", "TestFP:R_0603", value="changed"), symbol("B", "Missing:X"), symbol("C", "TestFP:C_0603"),
            symbol("D", "TestFP:C_0603"), symbol("A2", extends="A")), encoding="utf-8")
        (work / "footprints/TestFP.pretty/R_0603.kicad_mod").write_text(
            footprint("R_0603", ["${KAI_TEST_LIB}/3d/r.step"], extra), encoding="utf-8")

    def test_consumers_and_runs_of_a_library_change(self):
        uses_symbol = self.consumer("Sym", table="Shared", sch=schematic(
            ("Shared:A", "Local:X"), ("Shared:A", "Local:X"), ("Ghost:Y", "")))
        uses_board = self.consumer("Board", pcb=board("TestFP:R_0603", "TestFP:C_0603"))  # by the global table only
        neither = self.consumer("Neither", table="Shared", sch=schematic(("Shared:C", "TestFP:C_0603")))
        run, old, same, third = (self.library_run(n) for n in ("change", "old", "same", "third"))
        for r in (run, same):
            self.edit(r, extra='\t(descr "new")\n')
        self.edit(third, symbols=symbol_lib(symbol("Other")), extra='\t(descr "third")\n')
        before = tree_state(self.root)
        code, out, err = kai("impact", run)
        self.assertEqual(tree_state(self.root), before)
        self.assertEqual((code, out["complete"], out["unchecked"]), (0, True, []), err)
        items = {Path(c["path"]).name: c["items"] for c in out["changes"]}
        self.assertEqual(items, {"Main.kicad_sym": {"A": "changed", "A2": "added"},
                                 "R_0603.kicad_mod": {"R_0603": "changed"}})
        projects = {p["project"]: p for p in out["projects"]}
        self.assertEqual(set(projects), {uses_symbol, uses_board, neither})
        self.assertEqual([(u["nickname"], u["item"], u["where"], u["count"]) for u in projects[uses_symbol]["uses"]],
                         [("Shared", "A", "sch", 2)])
        self.assertEqual([(u["nickname"], u["item"], u["where"], u["count"]) for u in projects[uses_board]["uses"]],
                         [("TestFP", "R_0603", "pcb", 1)])
        self.assertEqual(projects[neither]["uses"], [])
        self.assertEqual({(n["kind"], n["nickname"]) for n in projects[uses_symbol]["unresolved_nicknames"]},
                         {("sym", "Ghost"), ("fp", "Local")})
        self.assertEqual({p["erc"] for p in projects.values()}, {"not_run"})
        states = {r["run"]: {(f["work_relation"], f["already_drifted"], f["will_refuse_after_publication"])
                             for f in r["files"]} for r in out["runs"]}
        self.assertEqual(states, {old.name: {("old", False, True)}, same.name: {("same", False, True)},
                                  third.name: {("third", False, True)}})

    def test_what_cannot_be_read_makes_the_preview_incomplete(self):
        self.consumer("Old", table="Shared", sch='(kicad_sch (version 20200310) (symbol (lib_id "Shared:A")))')
        busy, broken, run = (self.library_run(n) for n in ("busy", "broken", "change"))
        self.edit(run)
        (broken / "run.json").write_text("{")
        with lifecycle.run_lock(busy, "kai route"), mock.patch.object(lifecycle, "_held", {}):
            code, out, _ = kai("impact", run, "Lib/symbols/Main.kicad_sym")
        self.assertEqual((code, out["complete"], out["runs"]), (1, False, []))
        reasons = {Path(u["input"]).name: u["reason"] for u in out["unchecked"]}
        self.assertEqual(set(reasons), {"Old.kicad_sch", f"run {busy.name}", f"run {broken.name}"})
        self.assertIn("unstable", reasons[f"run {busy.name}"])
        code, out, _ = kai("impact", run, "Lib/README.md")
        self.assertEqual((code, out["complete"]), (2, False))
        self.assertIn("no change", out["error"])

    def test_a_derived_symbol_changes_with_its_parent_and_unparsed_symbols_are_undetermined(self):
        user = self.consumer("P", table="Shared", sch=schematic(("Shared:Child", "")))
        for text, change, complete in (
                (symbol_lib(symbol("A", value="v2"), symbol("Child", extends="A")), "parent_changed", True),
                (symbol_lib(symbol("Child", extends="A")), "parent_changed", True),
                ("(kicad_symbol_lib (version 20251024)", "undetermined", False)):
            source = self.lib / "symbols/Main.kicad_sym"
            original = source.read_bytes()
            source.write_text(symbol_lib(symbol("A"), symbol("Child", extends="A")), encoding="utf-8")
            try:
                run = self.library_run("change")
                (run / "work/Lib/symbols/Main.kicad_sym").write_text(text, encoding="utf-8")
                _, out, _ = kai("impact", run)
            finally:
                source.write_bytes(original)
                self.before = tree_state(self.root / "src")
            with self.subTest(change=change):
                self.assertEqual([(u["item"], u["change"]) for p in out["projects"] if p["project"] == user
                                  for u in p["uses"]], [("Child", change)])
                self.assertEqual(out["complete"], complete)

    def test_a_run_that_did_not_copy_a_model_is_not_reported_for_it(self):
        self.library_run("plain")
        run, copied = (Path(self.start(self.lib, "--new", "--with-3d", "--name", n)["run"]) for n in ("one", "two"))
        (run / "work/Lib/3d/r.step").write_text("changed model")
        code, out, err = kai("impact", run)
        self.assertEqual((code, [r["run"] for r in out["runs"]]), (0, [copied.name]), (out, err))

    def test_a_link_below_the_search_root_makes_the_preview_incomplete(self):
        run = self.library_run("change")
        self.edit(run)
        with tempfile.TemporaryDirectory() as far:
            junction(Path(far), self.root / "Linked")
            try:
                code, out, _ = kai("impact", run)
            finally:
                (os.rmdir if os.name == "nt" else os.unlink)(self.root / "Linked")
        self.assertEqual((code, [u["input"] for u in out["unchecked"]]), (1, [str(self.root / "Linked")]))

    def test_a_shared_sheet_is_unchecked_and_the_own_board_files_are_not(self):
        sheet = self.root / "Sheets/s.kicad_sch"
        sheet.parent.mkdir()
        sheet.write_text(schematic())
        pro = self.consumer("One", sch='(kicad_sch (version 20250114) (sheet (property "Sheetfile" '
                                       '"../Sheets/s.kicad_sch")))')
        with mock.patch.object(project, "_git_toplevel", lambda path: self.root):
            run = Path(self.start(pro)["run"])
        (run / "work/One/One.kicad_sch").write_text("(kicad_sch (version 20250114))")
        self.assertEqual(kai("impact", run)[0], 0)
        (run / "work/Sheets/s.kicad_sch").write_text(schematic(("X:Y", "")))
        code, out, _ = kai("impact", run)
        self.assertEqual((code, [u["input"] for u in out["unchecked"]]), (1, ["Sheets/s.kicad_sch"]))

    def test_a_project_run_finds_consumers_of_the_shared_folder_it_copied(self):
        for name in ("One", "Two"):
            self.consumer(name, sch=schematic(("Shared:A", "")), pcb='(kicad_pcb (version 20241229) (footprint "X:Y" '
                          '(model "${KIPRJMOD}/../src/Lib/3d/r.step")))')
            (self.root / name / "sym-lib-table").write_text(
                '(sym_lib_table (lib (name "Shared") (type "KiCad") '
                '(uri "${KIPRJMOD}/../src/Lib/symbols/Main.kicad_sym")))')
        with mock.patch.object(project, "_git_toplevel", lambda path: self.root):
            runs = [Path(self.start(self.root / n / f"{n}.kicad_pro", "--name", n)["run"]) for n in ("One", "Two")]
        self.assertEqual(core.read_json(runs[0] / "run.json")["copied_dirs"], ["One", "src"])
        lib = runs[0] / "work/src/Lib"
        (lib / "symbols/Main.kicad_sym").write_text(symbol_lib(symbol("A", value="v2")), encoding="utf-8")
        (lib / "3d/r.step").write_text("changed model")
        code, out, err = kai("impact", runs[0])
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(out["consumer_search_root"], str(self.root))
        uses = {Path(p["project"]).stem: [u.get("item") or Path(u["model"]).name for u in p["uses"]]
                for p in out["projects"]}
        self.assertEqual(uses, {"One": ["A", "r.step"], "Two": ["A", "r.step"]})
        self.assertEqual([(r["run"], len(r["files"])) for r in out["runs"]], [(runs[1].name, 2)])
