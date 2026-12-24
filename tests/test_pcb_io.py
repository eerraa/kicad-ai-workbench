"""P1 run I/O boundaries; no KiCad, private boards or real run folders."""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, pcb_io, run as run_module
from kai.run import Run


def junction(link, target):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class PCBIOTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.addCleanup(core.set_active_run, core._active_run)
        patch = mock.patch.object(run_module, "RUNS", self.tmp / "runs")
        patch.start()
        self.addCleanup(patch.stop)
        path = self.tmp / "runs" / "synthetic"
        for folder in ("work/p", "original/p", "scratch", "tmp"):
            (path / folder).mkdir(parents=True)
        (path / "run.json").write_text(json.dumps({
            "project_rel_dir": "p", "project_name": "tiny", "copied_dirs": ["p"]}), encoding="utf-8")
        for tree in ("work", "original"):
            (path / tree / "p" / "tiny.kicad_pcb").write_bytes(b"synthetic board\n")
            (path / tree / "p" / "tiny.kicad_pro").write_bytes(b"{}\n")
        self.run = Run(path)

    def board(self, relative):
        path = self.run.path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"another synthetic board\n")
        return path

    def test_public_json_resolver_preserves_run_and_cwd_semantics(self):
        path = self.run.path / "scratch" / "jobs.json"
        path.write_text("[]", encoding="utf-8")
        self.assertEqual(pcb_io.resolve_json_input(self.run, "scratch/jobs.json", field="/jobs"), path)
        before = Path.cwd()
        try:
            os.chdir(path.parent)
            self.assertEqual(pcb_io.resolve_json_input(self.run, "jobs.json", field="/jobs"), path)
        finally:
            os.chdir(before)
        with self.assertRaises(pcb_io.PCBIOError):
            pcb_io.resolve_json_input(self.run, str(self.tmp / "outside.json"), field="/jobs")

    def test_five_selectors_resolve_layout_not_marker_paths(self):
        edit = self.board("scratch/edit/placed/p/tiny.kicad_pcb")
        candidate = self.board("candidates/001-test/project/p/tiny.kicad_pcb")
        scratch = self.board("scratch/input/tiny.kicad_pcb")
        (edit.parents[1] / "kai-edit.json").write_text('{"pcb":"C:/wrong.kicad_pcb"}')
        (candidate.parents[2] / "candidate.json").write_text('{"pcb":"C:/wrong.kicad_pcb"}')
        for selector, expected in (
                ("work", self.run.path / "work/p/tiny.kicad_pcb"),
                ("original", self.run.path / "original/p/tiny.kicad_pcb"),
                ("edit:placed", edit), ("candidate:001-test", candidate),
                ("scratch:scratch/input/tiny.kicad_pcb", scratch)):
            with self.subTest(selector=selector):
                self.assertEqual(pcb_io.resolve_board(self.run, selector), expected)

    def test_arbitrary_paths_and_unknown_selectors_are_not_accepted(self):
        for selector in ("C:/outside.kicad_pcb", str(self.tmp / "board.kicad_pcb"),
                         "other", "scratch:work/p/tiny.kicad_pcb", "scratch:"):
            with self.subTest(selector=selector), self.assertRaises(pcb_io.PCBIOError):
                pcb_io.resolve_board(self.run, selector)

    def test_nul_selector_raises_structured_io_error(self):
        with self.assertRaises(pcb_io.PCBIOError) as raised:
            pcb_io.resolve_board(self.run, "scratch:scratch/bad\0.kicad_pcb")
        self.assertEqual(raised.exception.path, "/selector")
        self.assertEqual(raised.exception.errors[0]["path"], "/selector")
        self.assertTrue(raised.exception.reason)

    def test_escape_device_stream_and_ambiguous_paths_are_rejected(self):
        paths = ("scratch/../work/p/tiny.kicad_pcb", "../tiny.kicad_pcb",
                 "/scratch/tiny.kicad_pcb", r"\\server\share\board.kicad_pcb",
                 r"\\?\C:\board.kicad_pcb", "scratch/x:stream", "C:board.kicad_pcb",
                 "scratch//x.kicad_pcb", r"scratch\..\work\p\tiny.kicad_pcb")
        for path in paths:
            with self.subTest(path=path), self.assertRaises(pcb_io.PCBIOError):
                pcb_io.resolve_board(self.run, "scratch:" + path)

    def test_missing_board_and_wrong_file_kind_fail(self):
        self.board("scratch/input.txt")
        for selector in ("scratch:scratch/missing.kicad_pcb", "scratch:scratch/input.txt"):
            with self.subTest(selector=selector), self.assertRaises(pcb_io.PCBIOError):
                pcb_io.resolve_board(self.run, selector)

    def test_edit_and_output_labels_reuse_existing_rules(self):
        for label in ("../escape", ".", "name.", "CON", "nul.txt", "a/b", ""):
            with self.subTest(label=label):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(pcb_io.PCBIOError):
                    pcb_io.resolve_board(self.run, "edit:" + label)
                with self.assertRaises(pcb_io.PCBIOError):
                    pcb_io.allocate_output(self.run, label)
        self.assertTrue(pcb_io.allocate_output(self.run, "valid-label_1.2").is_dir())

    def test_candidate_ids_cannot_escape(self):
        for cid in ("../x", "..", ".", "x/y", "x:stream", ""):
            with self.subTest(cid=cid), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(pcb_io.PCBIOError):
                    pcb_io.resolve_board(self.run, "candidate:" + cid)

    def test_junction_inputs_are_rejected_even_when_target_stays_in_run(self):
        target = self.run.path / "work/p"
        link = self.run.path / "scratch/linked"
        junction(link, target)
        self.addCleanup(link.unlink if os.name != "nt" else link.rmdir)
        with self.assertRaises(pcb_io.PCBIOError):
            pcb_io.resolve_board(self.run, "scratch:scratch/linked/tiny.kicad_pcb")

    def test_hardlinked_input_is_rejected(self):
        link = self.run.path / "scratch/hard.kicad_pcb"
        os.link(self.run.path / "work/p/tiny.kicad_pcb", link)
        with self.assertRaises(pcb_io.PCBIOError):
            pcb_io.resolve_board(self.run, "scratch:scratch/hard.kicad_pcb")

    def test_hashes_include_absence_and_sidecar_state(self):
        board = pcb_io.resolve_board(self.run)
        hashes = pcb_io.input_hashes(self.run, board)
        self.assertEqual(hashes, {
            "board": hashlib.sha256(b"synthetic board\n").hexdigest(),
            "project": hashlib.sha256(b"{}\n").hexdigest(), "rules": None})
        self.assertEqual(pcb_io.resolve_board(self.run, expected_hashes=hashes), board)
        board.with_suffix(".kicad_dru").write_bytes(b"(rules)\n")
        with self.assertRaises(pcb_io.PCBIOError) as raised:
            pcb_io.check_input_hashes(self.run, board, hashes)
        self.assertEqual(raised.exception.path, "/input_hashes/rules")

    def test_board_and_project_changes_reject_stale_bindings(self):
        board = pcb_io.resolve_board(self.run)
        for suffix, key in ((".kicad_pcb", "board"), (".kicad_pro", "project")):
            hashes = pcb_io.input_hashes(self.run, board)
            board.with_suffix(suffix).write_bytes(b"changed\n")
            with self.subTest(key=key), self.assertRaises(pcb_io.PCBIOError) as raised:
                pcb_io.resolve_board(self.run, expected_hashes=hashes)
            self.assertEqual(raised.exception.path, "/input_hashes/" + key)

    def test_hardlinked_sidecar_is_not_hashed(self):
        board = pcb_io.resolve_board(self.run)
        os.link(board.with_suffix(".kicad_pro"), self.run.path / "scratch/shared.pro")
        with self.assertRaises(pcb_io.PCBIOError):
            pcb_io.input_hashes(self.run, board)

    def test_unique_analysis_and_temp_folders_stay_in_their_trees(self):
        a = pcb_io.allocate_output(self.run, "query")
        b = pcb_io.allocate_output(self.run, "query")
        temp = pcb_io.allocate_temp(self.run)
        self.assertNotEqual(a, b)
        self.assertEqual(a.parent, self.run.path / "scratch/pcb")
        self.assertEqual(temp.parent, self.run.path / "tmp")
        self.assertTrue(all(p.is_dir() for p in (a, b, temp)))

    def test_allocation_never_reuses_existing_unique_target(self):
        class FixedID:
            hex = "fixed"
        with mock.patch.object(pcb_io, "uuid4", return_value=FixedID()):
            first = pcb_io.allocate_output(self.run, "query")
            sentinel = first / "keep"
            sentinel.write_bytes(b"preserve")
            with self.assertRaises(pcb_io.PCBIOError):
                pcb_io.allocate_output(self.run, "query")
            self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_allocation_rejects_junction_output_parent(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        link = self.run.path / "scratch/pcb"
        junction(link, outside)
        self.addCleanup(link.unlink if os.name != "nt" else link.rmdir)
        with self.assertRaises(pcb_io.PCBIOError):
            pcb_io.allocate_output(self.run, "query")
        self.assertEqual(list(outside.iterdir()), [])

    def test_native_output_is_reserved_without_deleting_existing_files(self):
        path = pcb_io.fresh_scratch_file(self.run, "scratch/pcb/export/board.kicad_pcb")
        path.write_bytes(b"keep")
        with self.assertRaises(pcb_io.PCBIOError):
            pcb_io.fresh_scratch_file(self.run, "scratch/pcb/export/board.kicad_pcb")
        self.assertEqual(path.read_bytes(), b"keep")

    def test_scratch_policy_is_checked_before_general_fresh_output(self):
        original = self.run.path / "original/p/tiny.kicad_pcb"
        with self.assertRaises(pcb_io.PCBIOError):
            pcb_io.fresh_scratch_file(self.run, "original/p/tiny.kicad_pcb")
        self.assertEqual(original.read_bytes(), b"synthetic board\n")
        for path in ("work/x", "exports/x", "tmp/x", "scratch/../work/x", "scratch"):
            with self.subTest(path=path), self.assertRaises(pcb_io.PCBIOError):
                pcb_io.fresh_scratch_file(self.run, path)

    def test_hardlinked_output_is_not_removed_or_overwritten(self):
        board = self.run.path / "work/p/tiny.kicad_pcb"
        os.link(board, self.run.path / "scratch/hard.kicad_pcb")
        with self.assertRaises(pcb_io.PCBIOError):
            pcb_io.fresh_scratch_file(self.run, "scratch/hard.kicad_pcb")
        self.assertEqual(board.read_bytes(), b"synthetic board\n")

    def test_library_runs_are_not_pcb_inputs_or_outputs(self):
        self.run.meta["kind"] = "library"
        for operation in (lambda: pcb_io.resolve_board(self.run),
                          lambda: pcb_io.allocate_output(self.run, "query"),
                          lambda: pcb_io.allocate_temp(self.run)):
            with self.assertRaises(pcb_io.PCBIOError):
                operation()


if __name__ == "__main__":
    unittest.main()
