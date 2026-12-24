"""Exact-UUID lock preparation preserves copper and never edits work or source."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, run as runmod
from kai.pcb_contract import ContractError
from pcb_fixture_support import segment, uid
from test_lifecycle import kai


class LockPreparationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.path = self.root / "test"
        self.board = (
            '(kicad_pcb (version 20260206)\r\n'
            + segment(10, (1, 1), (3, 1)) + "\r\n"
            + segment(11, (3, 1), (5, 1)) + "\r\n"
            + f'(via (at 3 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") '
              f'(net 1) (uuid "{uid(12)}") (locked no))\r\n'
            + f'(footprint "Test:X" (uuid "{uid(100)}") (layer "F.Cu"))\r\n)\r\n'
        ).encode()
        for tree in ("original", "work"):
            folder = self.path / tree / "p"
            folder.mkdir(parents=True)
            (folder / "p.kicad_pcb").write_bytes(self.board)
            (folder / "p.kicad_pro").write_text("{}")
            (folder / "p.kicad_sch").write_text("(kicad_sch)")
        (self.path / "run.json").write_text(json.dumps({
            "name": "test", "project_name": "p", "project_rel_dir": "p",
            "copied_dirs": ["p"], "accepted": [],
            "source_project": str(Path(temporary.name) / "source" / "p.kicad_pro"),
        }))
        patch = mock.patch.object(runmod, "RUNS", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, None)
        self.run = runmod.Run(self.path)

    def test_selected_copper_is_locked_only_in_prepared_copy(self):
        from kai.pcb_lock import prepare_locks
        work = self.run.project_files()["pcb"]
        result = prepare_locks(self.run, "locks", [uid(10), uid(12)], core.sha256_file(work))
        target = Path(result["pcb"])
        expected = self.board.replace(
            f'(uuid "{uid(10)}"))'.encode(),
            f'(uuid "{uid(10)}") (locked yes))'.encode(),
        ).replace(b"(locked no)", b"(locked yes)")
        self.assertEqual(target.read_bytes(), expected)
        self.assertEqual(work.read_bytes(), self.board)
        self.assertEqual(self.run.project_files("original")["pcb"].read_bytes(), self.board)
        self.assertEqual(result["changed"], [uid(10), uid(12)])
        self.assertFalse(result["applied"])
        self.assertFalse(result["checked"])

    def test_the_command_prints_counts_and_the_file_with_every_id(self):
        ids = [uid(n) for n in range(1000, 1300)]
        for tree in ("original", "work"):
            board = self.path / tree / "p" / "p.kicad_pcb"
            board.write_bytes(self.board[:-3] + "".join(segment(n, (n, 1), (n, 2)) for n in range(1000, 1300)).encode()
                              + b")\r\n")
        core.write_json(self.path / "ids.json", ids)
        code, out, err = kai("pcb", "lock", self.path, "locks", "--ids", self.path / "ids.json",
                             "--board-sha256", core.sha256_file(self.run.project_files()["pcb"]))
        self.assertEqual(code, 0, err)
        shown = json.loads(out[:out.index("\nNOTICE: critical nets were never classified")])
        long = {"count": 300, "first": ids[:5]}
        self.assertEqual((shown["requested"], shown["changed"], shown["already_locked"]), (long, long, []))
        self.assertEqual(core.read_json(Path(shown["selection"]))["changed"], ids)
        (self.path / "critical-nets.json").write_text('{"nets": {')  # the copy is ready: no reason to stop
        code, out, err = kai("pcb", "lock", self.path, "again", "--ids", self.path / "ids.json",
                             "--board-sha256", core.sha256_file(self.run.project_files()["pcb"]))
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"NOTICE: critical-nets.json cannot be read: .*\nprepared only")

    def test_stale_board_is_refused_before_preparation(self):
        from kai.pcb_lock import prepare_locks
        with self.assertRaisesRegex(ContractError, "stale"):
            prepare_locks(self.run, "stale", [uid(10)], "0" * 64)
        self.assertFalse((self.path / "scratch" / "edit" / "stale").exists())

    def test_invalid_or_ambiguous_targets_are_not_partially_locked(self):
        from kai.pcb_lock import prepare_locks
        work = self.run.project_files()["pcb"]
        for targets in ([uid(10), uid(999)], [uid(100)], [uid(10), uid(10)]):
            with self.subTest(targets=targets), self.assertRaises(ContractError):
                prepare_locks(self.run, "invalid", targets, core.sha256_file(work))
            self.assertFalse((self.path / "scratch" / "edit" / "invalid").exists())
        work.write_bytes(self.board.replace(
            f'(uuid "{uid(11)}")'.encode(), f'(uuid "{uid(10)}")'.encode()))
        with self.assertRaisesRegex(ContractError, "ambiguous"):
            prepare_locks(self.run, "ambiguous", [uid(10)], core.sha256_file(work))
        self.assertFalse((self.path / "scratch" / "edit" / "ambiguous").exists())


if __name__ == "__main__":
    unittest.main()
