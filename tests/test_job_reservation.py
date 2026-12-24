"""Run creation jobs reserve scratch without replacing the project/library initializer."""
import argparse
import io
import json
import sys
from contextlib import redirect_stdout
from unittest import mock

from test_lifecycle import Base, Capture, kai
from kai import core, job_schema, lifecycle, library
from kai.job_schema import start_namespace


class ReservationTest(Base):
    def args(self):
        return argparse.Namespace(project=str(self.pro), name="reserved", profile="default",
                                  new=False, with_3d=False)

    def test_reserved_creation_retains_job_records_and_normal_source_copy(self):
        a = self.args()
        reservation = lifecycle.reserve_start(a, "a" * 32)
        path = self.runs / reservation["run_id"]
        job = path / "scratch" / "jobs" / ("a" * 32)
        (job / "request.json").write_text('{"preserved": true}', encoding="utf-8")
        self.assertFalse((path / "run.json").exists())
        self.assertFalse((path / "work").exists())
        out = Capture()
        with redirect_stdout(out):
            self.assertEqual(lifecycle.start_into_reservation(a, reservation), 0)
        self.assertEqual(json.loads(out.getvalue())["action"], "created")
        self.assertEqual(json.loads((job / "request.json").read_text()), {"preserved": True})
        self.assertEqual((path / "work" / "p" / "p.kicad_pro").read_text(), "{}")
        self.assertEqual(self.pro.read_text(), "{}")
        code, context, err = kai("start", self.pro)
        self.assertEqual((code, context["action"], context["run"]), (0, "resumed", str(path)), err)
        with self.assertRaises(ValueError):
            lifecycle.start_into_reservation(a, reservation)

    def test_resume_reservation_uses_existing_run_without_recopies(self):
        path = self.new_run()
        reservation = lifecycle.reserve_start(self.args(), "b" * 32)
        self.assertEqual((reservation["action"], reservation["run_id"]), ("resumed", path.name))
        with redirect_stdout(Capture()):
            self.assertEqual(lifecycle.start_into_reservation(self.args(), reservation), 0)
        self.assertEqual(len(list(self.runs.iterdir())), 1)

    def test_a_request_of_a_closed_run_starts_no_second_run(self):
        request = {"schema": "kai.job-request/1", "request_id": "c" * 32, "operation": "run.start",
                   "parameters": {"source": str(self.pro), "new": True}}
        a = start_namespace(job_schema.validate_request(request))
        with redirect_stdout(Capture()):  # one request created the run, a second one resumed it
            self.assertEqual(lifecycle.start_into_reservation(a, lifecycle.reserve_start(a, "c" * 32)), 0)
        run, = self.runs.iterdir()
        reservation = lifecycle.reserve_start(self.args(), "d" * 32)
        self.assertEqual((reservation["action"], reservation["run_id"]), ("resumed", run.name))
        self.assertEqual(kai("close", run, "--status", "done")[0], 0)
        archive, = self.archive.iterdir()
        self.assertEqual(json.loads((archive / "close.json").read_text(encoding="utf-8"))["jobs"], ["c" * 32, "d" * 32])
        with self.assertRaisesRegex(ValueError, "closed now"):
            lifecycle.reserve_start(self.args(), "d" * 32)
        with mock.patch.object(core, "DATA_ROOT", self.root), mock.patch.object(core, "RUNS", self.runs), \
                mock.patch.object(sys, "stdin", io.BytesIO(json.dumps(request).encode())):
            code, out, err = kai("job", "submit", "--request", "-")
        self.assertEqual(code, 2)
        self.assertIn(archive.name, json.dumps(out) + err)
        self.assertEqual(list(self.runs.iterdir()), [])
        self.assertEqual(lifecycle.reserve_start(self.args(), "e" * 32)["action"], "created")

    def test_only_the_records_of_a_closed_run_say_that_a_request_was_used(self):
        run = kai("start", self.pro)[1]["run"]
        self.assertEqual(kai("close", run, "--status", "abandoned", "--reason", "goes on in start-" + "f" * 32)[0], 0)
        self.assertEqual(lifecycle.reserve_start(self.args(), "f" * 32)["action"], "created")
        archive, = self.archive.iterdir()
        (archive / "close.json").write_text('{"jobs": ["' + "d" * 32)
        with self.assertRaisesRegex(ValueError, "closed now"):  # damaged: not known to be another request
            lifecycle.reserve_start(self.args(), "d" * 32)

    def test_library_reservation_reuses_the_same_initializer_destination(self):
        source = self.root / "parts.kicad_sym"
        source.write_text('(kicad_symbol_lib (version 20241209) (generator "test"))', encoding="utf-8")
        a = self.args()
        a.project = str(source)
        reservation = lifecycle.reserve_start(a, "f" * 32)
        path = self.runs / reservation["run_id"]
        with mock.patch.object(library, "run_cmd", return_value=(0, "", "", 0.0)), redirect_stdout(Capture()):
            self.assertEqual(lifecycle.start_into_reservation(a, reservation), 0)
        self.assertEqual((path / "work" / source.name).read_text(), source.read_text())
        self.assertEqual(json.loads((path / "run.json").read_text())["kind"], "library")
