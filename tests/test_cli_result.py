"""`kai --json`: one strict envelope per call, the human exit code, and a declared output class for every command."""
import argparse
import contextlib
import gc
import io
import json
import math
import subprocess
import sys
import tempfile
import time
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main, mock

from test_lifecycle import Base, Capture, kai
from kai import (board, cli, cli_result, core, dispatch, edit, job_runtime, job_schema, jobs, pcb_build,
                 pcb_sync, project)
from kai.job_inputs import digest


def leaves(parser, path=()):
    subs = [x for x in parser._actions if isinstance(x, argparse._SubParsersAction)]
    if subs:
        return [leaf for name, child in subs[0].choices.items() for leaf in leaves(child, (*path, name))]
    modes = [x.option_strings[0] for g in parser._mutually_exclusive_groups if g.required for x in g._group_actions]
    return [(*path, mode) for mode in modes] or [path]


def strict(text):
    """The one JSON value of an ASCII-only stdout; a second value, text or a NaN token fails."""
    text.encode("ascii")

    def refuse(token):
        raise AssertionError(f"{token} in machine output")
    return json.loads(text, parse_constant=refuse)


def machine(*argv):
    """(exit code, envelope, stderr) of `kai --json ...`."""
    out, err = Capture(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["--json", *map(str, argv)])
    return code, strict(out.getvalue()), err.getvalue()


class TableTest(TestCase):
    def test_every_leaf_command_declares_its_output(self):
        self.assertEqual(sorted(leaves(cli.build_parser())), sorted(cli_result.COMMANDS))
        for command, spec in cli_result.COMMANDS.items():
            with self.subTest(command=command):
                self.assertIn(spec.form, ("json", "mixed", "text", "raw"))
                if spec.kind in ("check", "analysis", "edit"):
                    self.assertTrue(spec.rule)

    def test_parsed_arguments_find_their_entry(self):
        parser = cli.build_parser()
        for argv, command in ((["pcb", "placement", "analyze", "R"], ("pcb", "placement", "analyze")),
                              (["edit", "R", "e", "--check"], ("edit", "--check")),
                              (["rules", "refresh", "R"], ("rules", "refresh")),
                              (["cli", "R", "--", "version"], ("cli",))):
            self.assertEqual(cli_result.command_of(parser, parser.parse_args(argv)), command)

    def test_only_a_flag_before_the_command_selects_the_envelope(self):
        for argv, expected in ((["--json", "list"], True), (["--wait-lock", "5", "--json", "list"], True),
                               (["--wait-lock=5", "--plan-only", "--js", "list"], True),
                               (["--wait-lock", "--json", "list"], True),
                               (["diff", "R", "--json"], False), (["cli", "R", "--json"], False), ([], False)):
            self.assertIs(cli_result.wanted(argv), expected, argv)
        self.assertTrue(cli.build_parser().parse_args(["diff", "R", "--json"]).json)


class EnvelopeTest(Base):
    def test_result_exit_state_and_report_hash(self):
        run = self.new_run("한글")
        report = run / "reports" / "drc-work.json"

        def run_drc(_pcb, _reports, _target):
            core.write_json(report, {"stored": True})
            return {"by_severity": {"error": 2, "warning": 1}, "by_type": {}, "excluded_by_type": {},
                    "ignored_checks": [], "unconnected_count": 3, "parity_count": 0, "parity": [],
                    "unconnected_by_net": {}}
        with mock.patch.object(board, "run_drc", run_drc), \
                mock.patch("kai.check_inputs.run_manifest", return_value={}), \
                mock.patch.object(project, "inputs_unchanged", return_value=False):
            human_code, human, _ = kai("drc", run)
            code, got, _ = machine("drc", run)
        self.assertEqual((human_code, code), (0, 0))
        self.assertEqual(got["data"], human)
        self.assertEqual((got["schema"], got["command"], got["kind"], got["run_id"]),
                         ("kai.cli-result/1", ["drc"], "check", run.name))
        self.assertEqual((got["execution"], got["error"], got["coverage"], got["messages"], got["notes"]),
                         ("completed", None, "complete", [], []))
        self.assertEqual(got["adoption"], {"status": "not_applicable", "blocking_count": None,
                                           "eligible_without_approval": False})
        self.assertEqual((got["counts"]["unconnected_count"], got["counts"]["by_severity"]),
                         (3, {"error": 2, "warning": 1}))
        self.assertEqual(got["reports"], [{"role": "report", "path": str(report), "bytes": report.stat().st_size,
                                           "sha256": core.sha256_file(report)}])

    def test_new_run_and_run_with_non_finite_data(self):
        code, got, _ = machine("start", self.pro, "--new", "--name", "t", "--profile", "default")
        run = Path(got["data"]["run"])
        self.assertEqual((code, got["run_id"], got["coverage"]), (0, run.name, "not_evaluated"))
        with mock.patch.object(cli, "cmd_pins", lambda a: core.print_json(
                {"a/b": [1.5, math.nan], "c": (-math.inf,)})):
            code, got, _ = machine("pins", run, "U1")
        self.assertEqual((code, got["data"]), (0, {"a/b": [1.5, None], "c": [None]}))
        self.assertEqual(got["notes"], ["non-finite number nan at /a~1b/1 reported as null",
                                        "non-finite number -inf at /c/0 reported as null"])

    def test_refusal_usage_error_and_exception_keep_the_human_exit_code(self):
        run = self.new_run()
        for argv, kind, text in ((["erc", "no-such-run"], "refused", "run not found"),
                                 (["libcheck", run], "refused", "library runs"),
                                 (["edit", run, "e", "--apply"], "refused", "--apply needs --reason"),
                                 (["erc"], "usage", "arguments are required"),
                                 (["pcb", "nope"], "usage", "invalid choice"),
                                 (["pcb", "query", run, "--geometry", "scratch/none.json"], "refused", "/geometry")):
            with self.subTest(argv=argv):
                human = kai(*argv)[0]
                code, got, err = machine(*argv)
                self.assertEqual((code, got["exit_code"], got["execution"]), (human, 2, "refused"))
                self.assertEqual(got["error"]["type"], kind)
                self.assertIn(text, got["error"]["message"])
                self.assertIn(text, err)
                self.assertNotIn(got["coverage"], ("complete", "partial", "skipped"))
                self.assertIsNone(got["data"])
        with mock.patch.object(cli, "cmd_pins", side_effect=RuntimeError("boom")):
            code, got, err = machine("pins", run, "U1")
        self.assertEqual((code, got["execution"], got["error"]), (1, "failed", {"type": "RuntimeError",
                                                                               "message": "boom"}))
        self.assertIn("Traceback", err)

    def test_value_json_cannot_hold_is_an_error_in_the_envelope(self):
        run = self.new_run()
        for value, kind in (({"a": {1}}, "TypeError"), ({math.nan: 1}, "ValueError")):
            with mock.patch.object(cli, "cmd_pins", lambda a: core.print_json(value)):
                code, got, _ = machine("pins", run, "U1")
            self.assertEqual((code, got["execution"], got["error"]["type"], got["data"]), (1, "failed", kind, None))

    def test_exit_code_of_another_program_is_not_a_refusal(self):
        run = self.new_run()
        for argv, handler, data in ((["export", run, "gerbers"], "cmd_export", {"ok": False, "errors": ["x"]}),
                                    (["review-merge", run], "cmd_review_merge", {"error": "x", "gate_rc": 2})):
            with mock.patch.object(cli, handler, lambda a: core.print_json(data) or 2):
                code, got, _ = machine(*argv)
            self.assertEqual((code, got["execution"]), (2, "failed"), argv)
            self.assertNotEqual((got["error"] or {}).get("type"), "refused")

    def test_reported_error_and_help_are_enveloped(self):
        code, got, _ = machine("job", "schema", "nope")
        self.assertEqual((code, got["execution"], got["error"]["type"]), (2, "refused", "refused"))
        self.assertEqual(got["error"]["message"], got["data"]["error"])
        code, got, _ = machine("--version")
        self.assertEqual((code, got["kind"], got["messages"]), (0, None, [f"kai {got['kai_version']}"]))

    def test_text_commands_register_a_result_and_keep_their_text(self):
        run = self.new_run()
        human = kai("report", run)
        code, got, _ = machine("report", run)
        path = run / "reports" / "REPORT.md"
        self.assertEqual((code, got["messages"], got["data"]), (0, human[1].splitlines(), {"report": str(path)}))
        self.assertEqual(got["reports"][0]["sha256"], core.sha256_file(path))

        def context(a):
            (run / "reports" / "review-context-work.md").write_text("x\n", encoding="utf-8")
            print("context")
            return 0
        with mock.patch.object(cli, "cmd_context", context):
            code, got, _ = machine("context", run)
        self.assertEqual((code, got["data"], got["messages"], got["notes"]), (0, None, ["context"], []))
        self.assertEqual([r["role"] for r in got["reports"]], ["review-context-work"])
        self.assertTrue(got["reports"][0]["sha256"])
        with mock.patch.object(cli, "cmd_pins", return_value=0):
            self.assertEqual(machine("pins", run, "U1")[1]["notes"], ["the command gave no structured result"])

    def test_diff_uses_its_structured_form_only_in_the_envelope(self):
        run = self.new_run()
        seen = []

        def diff(a):
            seen.append(a.json)
            core.print_json({"result": str(run / "gone.json"), "ok": True})
            return 0
        with mock.patch.object(cli, "cmd_diff", diff):
            kai("diff", run)
            _, got, _ = machine("diff", run)
        self.assertEqual(seen, [False, True])
        self.assertEqual(got["reports"], [{"role": "result", "path": str(run / "gone.json"), "sha256": None,
                                           "bytes": None}])  # an unreadable report is named, never hashed

    def test_a_reason_in_the_result_becomes_the_error_message(self):
        run = self.new_run()
        for data, code, message in (
                ({"error": "e", "reason": "r"}, 1, "e"), ({"error": None, "reason": "r"}, 1, "r"),
                ({"errors": ["a", "b"]}, 1, "a; b"), ({"errors": [], "blockers": []}, 1, None),
                ({"blockers": [{"id": "x", "reason": "taken"}, "plain"]}, 2, "taken; plain"),
                ({"route": {"error": "router"}}, 1, "router"), ({"delete_error": "busy"}, 1, "busy"),
                ({"verdict": {"status": "FAIL", "reasons": ["a", "b"]}}, 1, "a; b"),
                ({"unchecked": [{"input": "x", "reason": "locked"}]}, 1, "locked"),
                ({"reason": "r"}, 0, None), ({"count": 1}, 1, None)):
            def command(a, data=data, code=code):
                core.print_json(data)
                return code
            with self.subTest(data=data), mock.patch.object(cli, "cmd_pins", command):
                got = machine("pins", run, "U1")[1]
                self.assertEqual((got["error"] and got["error"]["message"], got["exit_code"], got["data"]),
                                 (message, code, data))

    def test_a_review_plan_names_its_file_not_the_packet_folder(self):
        self.assertEqual(cli_result.COMMANDS["review", "plan"].reports, ("path",))

    def test_kicad_cli_text_and_exit_code_pass_through(self):
        run = self.new_run()
        rec = {"stdout": "10.0.0\r\nµ\r\n", "stderr": "", "rc": 2}
        with mock.patch("kai.kicli.execute", return_value=rec):
            code, got, _ = machine("cli", run, "version")
        self.assertEqual((code, got["execution"], got["error"], got["messages"]), (2, "failed", None, ["10.0.0", "µ"]))

    def staged(self, run, blocking):
        """An edit report with the gate's blockers and the pcb_build result that names it."""
        rep = {"label": "e", "acceptance": {"blocking": blocking, "route_findings": []}, "drc": {"regressions": []}}
        core.write_json(run / "reports" / "edit-e.json", rep)
        data = dict.fromkeys(("changes", "generated_ids", "locked_changes", "critical_net_changes"), [])
        record = run / "scratch" / "build"
        core.write_json(record / "result.json", {})
        return SimpleNamespace(record=record, result={"data": data, "warnings": []}, edit_report=rep,
                               blocking=blocking, metadata_changes=[], locked_metadata_changes=[], applied_entries=[])

    def test_built_copy_is_never_adoptable_without_approval(self):
        run = self.new_run()
        core.write_json(run / "scratch" / "d.json", {})
        for blocking, status in (([], "needs_review"), (["short"], "blocked")):
            built = self.staged(run, blocking)
            with mock.patch.object(pcb_build, "load_delta"), \
                    mock.patch.object(pcb_build, "build", return_value=built), \
                    mock.patch.object(edit, "print_edit_summary", lambda run, rep: print("summary")):
                code, got, _ = machine("pcb", "build", run, "e", "--spec", "scratch/d.json")
            self.assertEqual((code, got["execution"], got["coverage"]), (0, "completed", "complete"))
            self.assertEqual(got["adoption"], {"status": status, "blocking_count": len(blocking),
                                               "eligible_without_approval": False})
            self.assertEqual(got["messages"][0], "summary")
            self.assertEqual(got["data"]["command"], "kai pcb build")
            self.assertEqual([r["role"] for r in got["reports"]], ["result", "edit_report"])

    def test_long_id_lists_are_counted_on_stdout_and_whole_in_the_record(self):
        run = self.new_run()
        core.write_json(run / "scratch" / "d.json", {})
        ids = [f"00000000-0000-0000-0000-{n:012x}" for n in range(3000)]
        blocking = [f"blocker {n}" for n in range(30)]
        built = self.staged(run, blocking)
        built.result["data"].update(changes=ids, generated_ids=ids[:3], locked_changes=ids, critical_net_changes=ids)
        built.metadata_changes = [{"id": i, "ref": "R1", "ops": ["footprint_value"], "locked": False} for i in ids]
        built.applied_entries = [{"id": i, "pad_ids": ids} for i in ids[:2]]
        plan = SimpleNamespace(delta={"operations": [], "new_nets": []}, matched_count=0, to_instantiate=[],
                               to_update=[], preserved_board_only=[], excluded_from_board=[], kept_position_exclusions=[],
                               extra_board_footprints=[], blockers=[])
        outcome = SimpleNamespace(plan=plan, ok=True, selector="work", dry_run=False, changed=True, idempotent=False,
                                  warnings=blocking, parity=None, build=built, exit_code=0)
        long = {"count": 3000, "first": ids[:5]}
        for command, spec in (("build", ("--spec", "scratch/d.json")), ("sync", ())):
            for classified in (False, True):
                with self.subTest(command=command, classified=classified):
                    (run / "critical-nets.json").unlink(missing_ok=True)
                    if classified:
                        core.write_json(run / "critical-nets.json", {"nets": {}})
                    with mock.patch.object(pcb_build, "load_delta"), \
                            mock.patch.object(pcb_build, "build", return_value=built), \
                            mock.patch.object(pcb_sync, "sync", return_value=outcome), \
                            mock.patch.object(edit, "print_edit_summary", lambda run, rep: print("summary")):
                        code, text, _ = kai("pcb", command, run, "e", *spec)
                        _, got, _ = machine("pcb", command, run, "e", *spec)
                    self.assertEqual(code, 0)
                    self.assertLess(len(text), 8000)
                    shown = json.loads(text[:text.index("\nsummary\n")])
                    self.assertEqual(shown, got["data"])
                    self.assertEqual((shown["changes"], shown["generated_ids"], shown["locked_changes"]),
                                     (3000, ids[:3], long))
                    self.assertEqual(shown["metadata_changes"]["count"], 3000)
                    self.assertEqual(shown["blocking"], blocking)
                    whole = core.read_json(Path(shown["summary"]))
                    self.assertEqual((whole["locked_changes"], whole["metadata_changes"], whole["blocking"]),
                                     (ids, built.metadata_changes, blocking))
                    if command == "sync":
                        self.assertEqual(shown["applied_entries"][0]["pad_ids"], long)
                        self.assertEqual((whole["applied_entries"], shown["warnings"]),
                                         (built.applied_entries, blocking))
                    # A missing classification is neither an empty list nor a blocker; print_edit_summary names it.
                    self.assertEqual((shown["critical_net_changes"], whole["critical_net_changes"]),
                                     (long, ids) if classified else (None, None))
                    self.assertEqual(got["adoption"]["blocking_count"], len(blocking))

    def test_dry_run_sync_and_edit_check(self):
        run = self.new_run()
        plan = SimpleNamespace(delta={"operations": [], "new_nets": []}, matched_count=0, to_instantiate=[],
                               to_update=[], preserved_board_only=[], excluded_from_board=[], kept_position_exclusions=[],
                               extra_board_footprints=[], blockers=["x"])
        outcome = SimpleNamespace(plan=plan, ok=False, selector="work", dry_run=True, changed=False, idempotent=False,
                                  warnings=[], parity=None, build=None, exit_code=1)
        with mock.patch.object(pcb_sync, "sync", return_value=outcome):
            code, got, _ = machine("pcb", "sync", run, "e", "--dry-run")
        self.assertEqual((code, got["execution"], got["coverage"], got["adoption"]["status"]),
                         (1, "failed", "skipped", "blocked"))
        rep = self.staged(run, ["short"]).edit_report
        with mock.patch.object(edit, "edit_check", return_value=rep), \
                mock.patch.object(edit, "print_edit_summary", lambda run, rep: print("summary")):
            human = kai("edit", run, "e", "--check")
            code, got, _ = machine("edit", run, "e", "--check")
        self.assertEqual(human[:2], (0, "summary\n"))
        self.assertEqual((code, got["command"], got["messages"]), (0, ["edit", "--check"], ["summary"]))
        self.assertEqual((got["data"]["blocking"], got["adoption"]["status"]), (["short"], "blocked"))
        rep.update(drc={"regressions": ["unconnected 0 -> 2"]}, erc={"regressions": ["errors 0 -> 1"]})
        rep["acceptance"].update(later_findings=["needs approval"], diagnostics={"rules": {}})
        core.write_json(run / "reports" / "edit-e.json", rep)
        with mock.patch.object(edit, "edit_check", return_value=rep), mock.patch.object(edit, "print_edit_summary"):
            _, got, _ = machine("edit", run, "e", "--check")
        self.assertEqual(got["data"]["regressions"], ["unconnected 0 -> 2", "errors 0 -> 1"])
        self.assertEqual(got["counts"]["regression_count"], 2)
        self.assertEqual(got["data"]["later_findings"], ["needs approval"])  # every gate list, not a fixed few
        self.assertNotIn("diagnostics", got["data"])
        (run / "reports" / "edit-e.json").write_text("{}", encoding="utf-8")  # an unusable report assesses nothing
        with mock.patch.object(edit, "edit_check", return_value=rep), mock.patch.object(edit, "print_edit_summary"):
            _, got, _ = machine("edit", run, "e", "--check")
        self.assertEqual((got["coverage"], got["adoption"]["status"]), ("unavailable", "not_evaluated"))
        self.assertIn("result not assessed", got["notes"][0])


class ProcessTest(TestCase):
    def test_refusal_does_not_keep_its_callers_objects_alive(self):
        """A caller's open file must close when the refusal is handled, not at a later garbage collection."""
        class Handle:
            pass
        kept = []

        def refuse():
            handle = Handle()
            kept.append(weakref.ref(handle))
            core.die("refused")
        gc.disable()
        self.addCleanup(gc.enable)
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                refuse()
            except SystemExit as exc:
                self.assertEqual((exc.code, exc.message), (2, "refused"))
        self.assertIsNone(kept[0]())

    def test_stdout_is_ascii_json_and_human_output_is_unchanged(self):
        value = {"경로": "한글", "n": 1}
        code = ("import sys\nfrom unittest import mock\nfrom kai import cli, integrate\n"
                f"with mock.patch.object(integrate, 'integration_status', return_value={value!r}):\n"
                "    sys.exit(cli.main(sys.argv[1:]))\n")
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "probe.py"
            script.write_text(code, encoding="utf-8")

            def call(*argv):
                return subprocess.run([sys.executable, "-X", "utf8", script, *argv], capture_output=True, timeout=60,
                                      env=core.tool_env({"PYTHONPATH": str(Path(cli.__file__).parents[1])}))
            human, envelope = call("integrate", "status"), call("--json", "integrate", "status")
        self.assertEqual((human.returncode, envelope.returncode), (0, 0), (human.stderr, envelope.stderr))
        self.assertEqual(human.stdout.decode("utf-8").splitlines(),
                         json.dumps(value, indent=1, ensure_ascii=False).splitlines())
        self.assertEqual(strict(envelope.stdout.decode("ascii"))["data"], value)


class JobOutputTest(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(core, "RUNS", self.runs)
        patch.start()
        self.addCleanup(patch.stop)

    def finished(self, handler):
        """A finished worker of a job whose dispatch runs `handler`, with stdout as the worker writes it."""
        run = self.new_run()
        request = job_schema.validate_request(dict(jobs.catalog("run.status")["example"], run_id=run.name))
        directory = run / "scratch" / "jobs" / request["request_id"]
        directory.mkdir(parents=True)
        state = {"schema": "kai.job/1", "run_id": run.name, "job_id": request["request_id"],
                 "operation": "run.status", "operation_receipt": "operation.json", "request_sha256": digest(request),
                 "state": "running", "deadline_at": time.time() + 10}
        core.write_json(directory / "status.json", state)
        core.write_json(directory / "request.json", request)
        core.write_json(directory / "pins.json", {"workbench": str(core.WORKBENCH.resolve()), "data_root":
                        str(core.DATA_ROOT.resolve()), "interpreter": str(core.VENV_PY)})
        with mock.patch.object(dispatch, "execute_request", handler), contextlib.redirect_stderr(Capture()), (
                directory / "stdout.log").open("w", encoding="utf-8") as out, contextlib.redirect_stdout(out), (
                mock.patch.multiple(core, KICAD_CONFIG_HOME=None, KICAD_CACHE_HOME=None)):
            self.assertEqual(job_runtime.execute(run.name, request["request_id"]), 0)
        return run, directory, state

    def output(self, run, directory, state):
        job_runtime._finish(directory, state, "completed", 0)
        return jobs.status(run.name, state["job_id"])["result"]

    def test_mixed_and_text_stdout_keep_the_structured_result(self):
        def mixed(*_args, **_kw):
            print("text first")
            core.print_json({"value": "값"})
            print("text after")
            return 0

        def text(*_args, **_kw):
            core.give_result({"value": 2})
            print("text")
            return 0
        for handler, expected in ((mixed, {"value": "값"}), (text, {"value": 2})):
            result = self.output(*self.finished(handler))
            self.assertEqual(result["command_output"], expected)
            self.assertIn("output", {a["kind"] for a in result["artifacts"]})

    def test_non_finite_numbers_are_null_with_a_note(self):
        def handler(*_args, **_kw):
            core.print_json({"x": math.inf})
            return 0
        run, directory, state = self.finished(handler)
        self.assertEqual(self.output(run, directory, state)["command_output"], {"x": None})
        self.assertEqual(core.read_json(directory / "output.json")["notes"],
                         ["non-finite number inf at /x reported as null"])

    def test_changed_output_file_is_not_reported(self):
        def handler(*_args, **_kw):
            core.give_result({"value": 1})
            print("text")
            return 0
        run, directory, state = self.finished(handler)
        (directory / "output.json").write_text('{"data": {"value": 9}}', encoding="utf-8")
        self.assertIsNone(self.output(run, directory, state)["command_output"])


if __name__ == "__main__":
    main()
