"""Fail-first integration and guard tests for supervised `kai pcb script` (C12)."""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kai import core, dispatch, edit, job_schema  # noqa: E402
from kai.core import read_json, sha256_file  # noqa: E402
from test_phase3_staging_gate_jlcpcb import KICAD, Phase3RunBase, build_clean_two_resistor_project, kai  # noqa: E402


def _leading_json(text: object) -> dict:
    if isinstance(text, dict):
        return text
    return json.JSONDecoder().raw_decode(str(text).lstrip())[0]


class PcbScriptTest(Phase3RunBase):
    """Live KiCad 10 execution plus pre-execution refusal and job exclusion checks."""

    @unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
    def test_pad_resize_and_timeout_under_real_kicad(self):
        pro = build_clean_two_resistor_project(self.root / "src-script")
        run_dir = self.start_run(pro, "pcb-script")
        rc, prep, err = kai("edit", run_dir, "sc1", "--prepare")
        self.assertEqual(rc, 0, err)
        copy_root = Path(prep["edit_copy"])
        copy_pcb = copy_root / "proj" / "p.kicad_pcb"
        copy_pro = copy_root / "proj" / "p.kicad_pro"
        work_pcb = run_dir / "work" / "proj" / "p.kicad_pcb"

        work_before = work_pcb.read_bytes()
        pcb_before = copy_pcb.read_bytes()
        pcb_before_sha = sha256_file(copy_pcb)
        pro_before = copy_pro.read_bytes()

        # 1. Pad resize script updates copy PCB, preserves .kicad_pro, writes receipt + edit --check report.
        resize_script = self.outside / "resize_pad.py"
        resize_script.write_text(
            "def edit(board, pcbnew, kai):\n"
            "    assert callable(kai.via_width) and callable(kai.delete_item) and callable(kai.item_uuid)\n"
            "    fp = next(f for f in board.GetFootprints() if f.GetReference() == 'R1')\n"
            "    pad = next(p for p in fp.Pads() if p.GetNumber() == '1')\n"
            "    pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.9), pcbnew.FromMM(0.8)))\n"
            "    return {'pad_uuid': kai.item_uuid(pad)}\n",
            encoding="utf-8",
        )
        resize_sha = sha256_file(resize_script)

        rc, out, err = kai("pcb", "script", run_dir, "sc1", "--script", resize_script)
        self.assertEqual(rc, 0, err or out)
        summary = _leading_json(out)
        self.assertEqual(summary["command"], "kai pcb script")
        self.assertEqual(summary["script_sha256"], resize_sha)
        self.assertEqual(summary["returncode"], 0)
        self.assertEqual(work_pcb.read_bytes(), work_before)
        self.assertEqual(copy_pro.read_bytes(), pro_before)
        self.assertNotEqual(copy_pcb.read_bytes(), pcb_before)

        pcb_after_sha = sha256_file(copy_pcb)
        self.assertEqual(summary["board_sha256_before"], pcb_before_sha)
        self.assertEqual(summary["board_sha256_after"], pcb_after_sha)

        copied_script = Path(summary["script"])
        self.assertTrue(copied_script.is_file())
        self.assertTrue(copied_script.is_relative_to(run_dir / "scratch"))
        self.assertEqual(sha256_file(copied_script), resize_sha)

        receipt_path = Path(summary["receipt"])
        self.assertTrue(receipt_path.is_file())
        self.assertTrue(receipt_path.is_relative_to(run_dir / "scratch"))
        receipt = read_json(receipt_path)
        self.assertEqual(receipt["script_sha256"], resize_sha)
        self.assertEqual(receipt["board_sha256_before"], pcb_before_sha)
        self.assertEqual(receipt["board_sha256_after"], pcb_after_sha)
        self.assertEqual(receipt["returncode"], 0)
        self.assertIsInstance(receipt["elapsed_s"], (int, float))
        self.assertGreaterEqual(receipt["elapsed_s"], 0.0)
        self.assertTrue(receipt["published"])

        rep_path = run_dir / "reports" / "edit-sc1.json"
        self.assertTrue(rep_path.is_file())
        rep = read_json(rep_path)
        self.assertEqual(rep["copy_sha256"]["proj/p.kicad_pcb"], pcb_after_sha)
        self.assertEqual(rep["copy_sha256"]["proj/p.kicad_pro"], sha256_file(copy_pro))
        self.assertIn("drc", rep)
        self.assertIn("acceptance", rep)
        self.assertEqual(rep["script"]["script_sha256"], resize_sha)

        facts_copy = read_json(run_dir / "reports" / "edit-sc1" / "facts-copy.json")
        r1 = next(f for f in facts_copy["footprints"] if f["ref"] == "R1")
        pad1 = next(p for p in r1["pads"] if p["number"] == "1")
        self.assertEqual(pad1["size"], [0.9, 0.8])

        # 2. Never-ending script is terminated by short --timeout and leaves edit copy & report intact.
        pcb_before_hang = copy_pcb.read_bytes()
        rep_before_hang = rep_path.read_bytes()
        hang_script = self.outside / "hang.py"
        hang_script.write_text(
            "import time\n"
            "def edit(board, pcbnew, kai):\n"
            "    while True:\n"
            "        time.sleep(0.1)\n",
            encoding="utf-8",
        )
        hang_sha = sha256_file(hang_script)
        t0 = time.monotonic()
        rc, _out, err = kai("pcb", "script", run_dir, "sc1", "--script", hang_script, "--timeout", "1.5")
        elapsed = time.monotonic() - t0
        self.assertNotEqual(rc, 0)
        self.assertLess(elapsed, 15.0)
        self.assertIn("timed out", err.lower())
        self.assertEqual(copy_pcb.read_bytes(), pcb_before_hang)
        self.assertEqual(copy_pro.read_bytes(), pro_before)
        self.assertEqual(rep_path.read_bytes(), rep_before_hang)
        receipts = sorted((run_dir / "scratch" / "pcb").glob("script-*/receipt.json"))
        hang_receipts = [read_json(p) for p in receipts if read_json(p)["script_sha256"] == hang_sha]
        self.assertEqual(len(hang_receipts), 1)
        self.assertEqual(hang_receipts[0]["returncode"], 124)
        self.assertTrue(hang_receipts[0]["timed_out"])
        self.assertFalse(hang_receipts[0]["published"])
        self.assertIsNone(hang_receipts[0]["board_sha256_after"])

        # 3. Exception inside script exits nonzero and leaves edit copy & report untouched.
        boom_script = self.outside / "boom.py"
        boom_script.write_text(
            "def edit(board, pcbnew, kai):\n"
            "    raise RuntimeError('intentional script error')\n",
            encoding="utf-8",
        )
        rc, _out, err = kai("pcb", "script", run_dir, "sc1", "--script", boom_script)
        self.assertNotEqual(rc, 0)
        self.assertIn("intentional script error", err)
        self.assertEqual(copy_pcb.read_bytes(), pcb_before_hang)
        self.assertEqual(rep_path.read_bytes(), rep_before_hang)

    def test_refusals_and_job_exclusion(self):
        pro = build_clean_two_resistor_project(self.root / "src-guard")
        run_dir = self.start_run(pro, "pcb-script-guard")
        script = self.outside / "noop.py"
        script.write_text("def edit(board, pcbnew, kai):\n    pass\n", encoding="utf-8")

        # Missing prepared edit copy refused before running KiCad.
        with mock.patch.object(core, "run_cmd", side_effect=AssertionError("KiCad must not run")):
            rc, _out, err = kai("pcb", "script", run_dir, "missing", "--script", script)
            self.assertEqual(rc, 2, err)
            self.assertIn("no prepared edit copy", err)

            # Path hazard refused before touching filesystem.
            rc, prep, err = kai("edit", run_dir, "g1", "--prepare")
            self.assertEqual(rc, 0, err)
            rc, _out, err = kai("pcb", "script", run_dir, "g1", "--script", r"\\server\share\evil.py")
            self.assertEqual(rc, 2, err)
            self.assertIn("UNC", err)

            # STALE edit copy (work/ changed after prepare) refused.
            (run_dir / "work" / "proj" / "p.kicad_pro").write_text("{}\n", encoding="utf-8")
            rc, _out, err = kai("pcb", "script", run_dir, "g1", "--script", script)
            self.assertEqual(rc, 2, err)
            self.assertIn("work/ changed", err)

            # Applied label refused.
            meta_path = run_dir / "run.json"
            meta = read_json(meta_path)
            meta["accepted"].append({"candidate": "manual:g1", "snapshot": "s", "at": "t", "reason": "r"})
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            rc, _out, err = kai("pcb", "script", run_dir, "g1", "--script", script)
            self.assertEqual(rc, 2, err)
            self.assertIn("already applied", err)

        self.assertFalse(any("script" in op for op in dispatch.ACTIONS))
        self.assertFalse(any("script" in op for op in job_schema.PARAMETERS))


if __name__ == "__main__":
    unittest.main()
