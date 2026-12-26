"""Run lifecycle on synthetic projects: start (resume vs new), list, the run lock, close and the final verdict."""
import argparse
import datetime as dt
import errno
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SCRIPTS))
from kai import cli, core, lifecycle, project, report  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.core import sha256_file  # noqa: E402
from kai.run import Run  # noqa: E402

# A separate process that takes the run lock exactly as kai does, then holds it.
HOLDER = ("import sys, time; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
          "from kai import lifecycle; lifecycle.acquire_lock(Path(sys.argv[2]), 'kai route x'); "
          "print('locked', flush=True); time.sleep(120)")
# Racers sleep until a common start time, then try the lock once; the winner reports and holds it.
RACER = ("import sys, time; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
         "from kai import lifecycle; time.sleep(max(0, float(sys.argv[3]) - time.time())); "
         "lifecycle.acquire_lock(Path(sys.argv[2]), 'kai racer'); print('acquired', flush=True); time.sleep(120)")


def junction(target: Path, link: Path) -> None:
    if os.name == "nt":  # a junction needs no symlink privilege
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class Capture(io.StringIO):
    def reconfigure(self, **_kw):  # core.print_json reconfigures sys.stdout
        pass


def kai(*argv):
    """(exit code, parsed stdout JSON or text, stderr) of cli.main."""
    out, err = Capture(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main([str(x) for x in argv])
        except SystemExit as exc:
            code = exc.code
    text = out.getvalue()
    try:
        data = json.loads(text)
    except ValueError:
        data = text
    return code, data, err.getvalue()


def journal_at(run_dir: Path, event: str, at: dt.datetime):
    with open(run_dir / "journal.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": at.isoformat(timespec="seconds"), "event": event}) + "\n")


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.runs, self.archive = self.root / "runs", self.root / "archive"
        src = self.root / "src" / "p"
        src.mkdir(parents=True)
        (src / "p.kicad_pro").write_text("{}")
        (src / "p.kicad_sch").write_text("(kicad_sch)")
        (src / "p.kicad_pcb").write_text("(kicad_pcb)")
        self.pro = src / "p.kicad_pro"
        for p in (mock.patch.object(project, "RUNS", self.runs), mock.patch.object(lifecycle, "RUNS", self.runs),
                  mock.patch.object(runmod, "RUNS", self.runs),
                  mock.patch.object(lifecycle, "ARCHIVE", self.archive),
                  mock.patch.object(project, "tool_versions", lambda: {}),
                  mock.patch.object(project, "source_git_state", lambda path: None),
                  mock.patch.object(project, "_git_toplevel", lambda path: None)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)

    def new_run(self, name="t") -> Path:
        code, ctx, err = kai("start", self.pro, "--new", "--name", name, "--profile", "default")
        self.assertEqual(code, 0, err)
        return Path(ctx["run"])


class StartTest(Base):
    def test_resume_vs_new(self):
        code, ctx, _ = kai("start", self.pro, "--name", "t", "--profile", "default")
        self.assertEqual((code, ctx["action"]), (0, "created"))
        first = Path(ctx["run"])
        self.assertEqual(ctx["profile"], ["default"])
        self.assertIn("design_policy", ctx)
        self.assertTrue(Path(ctx["profile_notes"]).exists())
        self.assertEqual(ctx["gate"]["status"], "UNSET")
        self.assertEqual([e["event"] for e in ctx["recent_events"]], ["init"])
        self.assertTrue(ctx["next_step"]["command"].startswith("kai erc"))
        self.assertEqual((ctx["stale"], ctx["source_exists"], ctx["lock"]), (False, True, None))

        code, ctx, _ = kai("start", self.pro)
        self.assertEqual((ctx["action"], Path(ctx["run"]), ctx["other_runs"]), ("resumed", first, []))

        code, ctx, _ = kai("start", self.pro, "--new", "--name", "t")
        self.assertEqual(ctx["action"], "created")
        second = Path(ctx["run"])
        self.assertNotEqual(second, first)
        self.assertEqual([Path(o["path"]) for o in ctx["other_runs"]], [first])

        code, ctx, _ = kai("start", self.pro)  # same-second tie: the newer run wins
        self.assertEqual((ctx["action"], Path(ctx["run"])), ("resumed", second))
        journal_at(first, "erc", dt.datetime.now() + dt.timedelta(minutes=5))
        code, ctx, _ = kai("start", self.pro)
        self.assertEqual(Path(ctx["run"]), first)
        self.assertEqual([Path(o["path"]) for o in ctx["other_runs"]], [second])
        self.assertEqual(len(list(self.runs.iterdir())), 2)

    def test_project_folder_and_other_projects(self):
        code, ctx, _ = kai("start", self.pro.parent)  # a folder with one .kicad_pro
        self.assertEqual(ctx["action"], "created")
        other = self.root / "src" / "q"
        other.mkdir()
        (other / "q.kicad_pro").write_text("{}")
        (other / "q.kicad_sch").write_text("(kicad_sch)")
        code, ctx2, _ = kai("start", other / "q.kicad_pro")
        self.assertEqual(ctx2["action"], "created")
        self.assertNotEqual(ctx2["run"], ctx["run"])

    @unittest.skipUnless(os.name == "nt", "case-insensitive paths are a Windows property")
    def test_resume_matches_case_insensitively(self):
        first = self.new_run()
        code, ctx, _ = kai("start", str(self.pro).upper())
        self.assertEqual((ctx["action"], Path(ctx["run"])), ("resumed", first))

    def test_next_step_follows_the_journal(self):
        run_dir = self.new_run()
        run = Run(run_dir)
        step = lambda: lifecycle.next_step(Run(run_dir), lifecycle.read_journal(run_dir),  # noqa: E731
                                           json.loads((run_dir / "reports" / "final.json").read_text())
                                           if (run_dir / "reports" / "final.json").exists() else {})
        (run_dir / "reports").mkdir()
        (run_dir / "reports" / "erc-work.json").write_text("{}")
        self.assertIn("kai datasheets", step()["command"])
        run.meta["gate"] = {"status": "PASS", "reason": "r", "at": None}
        run.save()
        (run_dir / "candidates" / "c1").mkdir(parents=True)
        self.assertIn("kai compare", step()["command"])
        self.assertIn("c1", step()["why"])
        run.meta["accepted"] = [{"candidate": "c1", "reason": "r"}]
        run.save()
        self.assertTrue(step()["command"].startswith("kai final"))
        (run_dir / "reports" / "final.json").write_text(json.dumps({"verdict": {"status": "PASS", "reasons": []}}))
        run.journal("final")
        self.assertIn("kai close", step()["command"])
        run.journal("accept")
        self.assertTrue(step()["command"].startswith("kai final"))

    def test_format_warnings_on_create_and_resume_and_note_without_record(self):
        self.pro.with_suffix(".kicad_pcb").write_text('(kicad_pcb\n\t(version 20241229)\n\t(generator "pcbnew")\n)\n')
        self.pro.with_suffix(".kicad_sch").write_text('(kicad_sch\n\t(version 20260306)\n\t(generator "eeschema")\n)\n')
        calls = []

        def upgrade(cmd, **_kw):  # `kicad-cli <kind> upgrade --force <copy>`: resave in this KiCad's format
            calls.append([str(c) for c in cmd])
            v = {"pcb": 20260206, "sch": 20260306}[str(cmd[1])]
            Path(cmd[-1]).write_text(f"(kicad_{cmd[1]}\n\t(version {v})\n)\n")
            return 0, "", "", 0.1
        with mock.patch.object(project, "run_cmd", upgrade), \
                mock.patch.object(project, "tool_versions", lambda: {"kicad_cli": "10.0.7"}):
            code, ctx, err = kai("start", self.pro, "--name", "f")
        self.assertEqual((code, ctx["action"]), (0, "created"), err)
        (warning,) = ctx["warnings"]  # the schematic is in this KiCad's format already: no warning
        self.assertTrue(warning.startswith("p/p.kicad_pcb is in file format 20241229, older than format 20260206 "
                                           "that KiCad 10.0.7 writes"), warning)
        self.assertIn("cannot open the result", warning)
        self.assertEqual(err.count(f"kai: warning: {warning}"), 1)
        self.assertEqual((ctx["file_formats"]["pcb"]["status"], ctx["file_formats"]["sch"]["status"]),
                         ("older", "same"))
        self.assertEqual(len(calls), 2)
        self.assertNotIn(project.FORMATS_NOT_RECORDED, ctx["notes"])

        code, ctx, err = kai("start", self.pro)  # resumed: the recorded check is shown again
        self.assertEqual((ctx["action"], ctx["warnings"]), ("resumed", [warning]))
        self.assertEqual(err.count(f"kai: warning: {warning}"), 1)
        self.assertEqual(len(calls), 2)  # no new upgrade on resume

        meta_path = Path(ctx["run"]) / "run.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["file_formats"]["pcb"].update(source=20260206, status="same")
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        code, ctx, err = kai("start", self.pro)
        self.assertEqual((ctx["warnings"], ctx["notes"]), ([], []))
        self.assertNotIn("file format", err)

        del meta["file_formats"]  # a run created before the check
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        code, ctx, err = kai("start", self.pro)
        self.assertEqual((code, ctx["file_formats"], ctx["warnings"]), (0, None, []))
        self.assertEqual(ctx["notes"], [project.FORMATS_NOT_RECORDED])

    @unittest.skipUnless(os.name == "nt", "Windows drive-letter path checks")
    def test_start_reports_source_git_drift_and_missing_profile_paths(self):
        from kai import profiles as profmod
        pdir = self.root / "profiles"
        (pdir / "local").mkdir(parents=True)
        existing = self.root / "existing-ref"
        existing.mkdir()
        missing = self.root / "removed-worktree"
        (pdir / "local" / "custom.md").write_text(f"- ok: `{existing}`\n- old: `{missing}`\n", encoding="utf-8")
        (pdir / "local" / "custom.json").write_text(
            json.dumps({"design_policy": "frozen", "notes": "custom.md"}), encoding="utf-8"
        )
        state = {"repo": str(self.root / "src"), "branch": "hw/dev",
                 "commit": "1111111122222222333333334444444455555555", "uncommitted_changes_in_project": False}
        with mock.patch.object(profmod, "PROFILES", pdir), \
                mock.patch.object(project, "source_git_state", lambda path: dict(state)):
            code, ctx, err = kai("start", self.pro, "--name", "g", "--profile", "custom")
            self.assertEqual((code, ctx["action"]), (0, "created"), err)
            self.assertEqual(ctx["source_git"], state)
            self.assertEqual(ctx["source_git_current"], state)
            missing_warn = f"profile-notes.md references missing path: {missing}"
            self.assertIn(missing_warn, ctx["warnings"])
            self.assertFalse(any(str(existing) in w for w in ctx["warnings"]), ctx["warnings"])
            self.assertEqual(err.count(f"kai: warning: {missing_warn}"), 1)

            state = {**state, "commit": "aaaaaaaabbbbbbbbccccccccddddddddeeeeeeee",
                     "uncommitted_changes_in_project": True}
            code, ctx, err = kai("start", self.pro)
            self.assertEqual((code, ctx["action"]), (0, "resumed"), err)
            self.assertEqual(ctx["source_git"]["commit"][:8], "11111111")
            self.assertEqual(ctx["source_git_current"]["commit"][:8], "aaaaaaaa")
            self.assertTrue(ctx["source_git_current"]["uncommitted_changes_in_project"])
            self.assertTrue(any("source git moved since run creation: hw/dev@11111111 -> hw/dev@aaaaaaaa" in w
                                for w in ctx["warnings"]), ctx["warnings"])
            self.assertIn(missing_warn, ctx["warnings"])
            self.assertIn("source git moved since run creation", err)
            self.assertEqual(err.count(f"kai: warning: {missing_warn}"), 1)


class ListTest(Base):
    def test_list_flags_without_deleting(self):
        fresh = self.new_run("fresh")
        old = self.new_run("old")
        (old / "journal.jsonl").write_text("")
        journal_at(old, "init", dt.datetime.now() - dt.timedelta(days=30))
        meta = json.loads((old / "run.json").read_text(encoding="utf-8"))
        meta["source_project"] = str(self.root / "gone" / "x.kicad_pro")
        (old / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        stray = self.runs / "_scratch-folder"
        stray.mkdir()
        (stray / "f.bin").write_bytes(b"12345")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "big.bin").write_bytes(b"x" * 1000)
        junction(elsewhere, stray / "j")  # not followed for size
        junction(old, self.runs / "zz-link")  # a junction in runs/ to a run: listed, never treated as a run
        lifecycle.acquire_lock(fresh, "kai test")
        self.addCleanup(lifecycle.release_lock, fresh)

        code, data, _ = kai("list")
        self.assertEqual(code, 0)
        by = {e["name"]: e for e in data["runs"]}
        self.assertEqual(set(by), {fresh.name, old.name, stray.name, "zz-link"})
        self.assertFalse(by["zz-link"]["managed"])
        self.assertIn("link or junction", by["zz-link"]["note"])
        code, ctx, _ = kai("start", self.pro)
        self.assertNotEqual(Path(ctx["run"]).name, "zz-link")
        self.assertTrue(by[old.name]["stale"])
        self.assertFalse(by[fresh.name]["stale"])
        self.assertEqual(by[old.name]["source_exists"], False)
        self.assertEqual(by[fresh.name]["source_exists"], True)
        self.assertEqual(by[fresh.name]["gate"], "UNSET")
        self.assertIsNone(by[fresh.name]["final_verdict"])
        self.assertTrue(by[fresh.name]["lock"]["live"])
        self.assertFalse(by[stray.name]["managed"])
        self.assertEqual(by[stray.name]["size_bytes"], 5)
        self.assertGreater(by[fresh.name]["size_bytes"], 0)
        self.assertEqual((data["stale"], data["source_missing"], data["unmanaged"]),
                         ([old.name], [old.name], [stray.name, "zz-link"]))
        code, data, _ = kai("list", "--stale-days", "60")
        self.assertEqual(data["stale"], [])
        self.assertEqual(len(list(self.runs.iterdir())), 4)  # nothing deleted
        self.assertTrue((elsewhere / "big.bin").exists())


class LockTest(Base):
    def setUp(self):
        super().setUp()
        self.run_dir = self.new_run()
        from kai import export as exportmod
        core.write_json(self.run_dir / "reports" / "erc-work.json", {"by_severity": {}})
        core.write_json(self.run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        core.write_json(self.run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(self.run_dir)),
            "verified": 0, "quarantined": [],
        })

    def spawn(self, code, *args):
        # The interpreter itself: a Windows venv's python.exe is a launcher whose child would outlive kill() and
        # wait() for a moment and keep .kai-lock open while the test folder is deleted.
        child = subprocess.Popen([getattr(sys, "_base_executable", None) or sys.executable, "-c", code, str(SCRIPTS),
                                  *map(str, args)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True,
                                 env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
        def stop():
            child.kill()
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                pass
            for stream in (child.stdin, child.stdout, child.stderr):
                try:
                    stream.close()
                except OSError:
                    pass

        self.addCleanup(stop)
        return child

    @staticmethod
    def _readline_timeout(child, timeout=15.0) -> str:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(child.stdout.readline)
            try:
                return fut.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                child.kill()
                raise TimeoutError(f"child helper did not produce readiness line within {timeout}s") from None

    def holder(self):
        child = self.spawn(HOLDER, self.run_dir)
        self.assertEqual(self._readline_timeout(child).strip(), "locked", child.stderr.read() if child.poll() else "")
        return child

    def test_live_lock_refuses_mutating_commands_not_status(self):
        self.holder()
        self.assertTrue(lifecycle.read_lock(self.run_dir)["live"])
        code, _, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "r")
        self.assertEqual(code, 3)
        self.assertIn("is locked by `kai route x`", err)
        self.assertEqual(json.loads((self.run_dir / "run.json").read_text())["gate"]["status"], "UNSET")
        code, data, _ = kai("status", self.run_dir)
        self.assertEqual(code, 0)
        code, _, err = kai("close", self.run_dir, "--status", "abandoned")
        self.assertEqual(code, 3)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:  # also when called directly
            lifecycle.cmd_close(argparse.Namespace(run=str(self.run_dir), status="abandoned", reason="", keep=[]))
        self.assertEqual(cm.exception.code, 3)
        self.assertTrue(self.run_dir.exists())
        self.assertFalse(self.archive.exists())

    def test_lock_of_exited_process_is_ignored_and_released(self):
        child = self.holder()
        os.kill(lifecycle.read_lock(self.run_dir)["pid"], signal.SIGTERM)
        child.wait()
        rec = lifecycle.read_lock(self.run_dir)  # the record stays; the OS released the lock with the process
        self.assertEqual((rec["command"], rec["live"]), ("kai route x", False))
        code, data, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "r")
        self.assertEqual(code, 0, err)
        self.assertEqual(data["status"], "PASS")
        self.assertFalse((self.run_dir / ".kai-lock").exists())

    def test_wait_acquires_after_owner_releases_and_remains_reentrant(self):
        child = self.spawn(HOLDER.replace(
            "time.sleep(120)",
            "sys.stdin.readline(); lifecycle.release_lock(Path(sys.argv[2]))"), self.run_dir)
        self.assertEqual(child.stdout.readline().strip(), "locked")
        clock = [0.0]

        def release_owner(delay):
            self.assertGreater(delay, 0)
            clock[0] += delay
            child.stdin.write("release\n")
            child.stdin.flush()
            self.assertEqual(child.wait(timeout=10), 0)

        # Only fake the lock's clock. On POSIX child.wait(timeout=...) itself polls with time.sleep.
        with mock.patch.object(lifecycle, "time", wraps=time, monotonic=lambda: clock[0], sleep=release_owner):
            with lifecycle.run_lock(self.run_dir, "waiting", wait_timeout=1):
                self.assertGreater(clock[0], 0)
                self.assertEqual(lifecycle.read_lock(self.run_dir)["command"], "waiting")
                with lifecycle.run_lock(self.run_dir, "nested"):
                    self.assertTrue(lifecycle.holds_lock(self.run_dir))
                self.assertTrue(lifecycle.holds_lock(self.run_dir))
        self.assertFalse(lifecycle.holds_lock(self.run_dir))

    def test_default_wait_settles_incomplete_record_then_refuses_known_holder(self):
        child = self.spawn(HOLDER.replace(
            "print('locked', flush=True); time.sleep(120)",
            "path = Path(sys.argv[2]) / lifecycle.LOCK_NAME; record = path.read_bytes(); "
            "path.write_bytes(b''); print('locked', flush=True); sys.stdin.readline(); "
            "path.write_bytes(record); print('recorded', flush=True); time.sleep(120)"), self.run_dir)
        self.assertEqual(child.stdout.readline().strip(), "locked")
        clock = [0.0]

        def finish_record(delay):
            self.assertGreater(delay, 0)
            clock[0] += delay
            child.stdin.write("finish\n")
            child.stdin.flush()
            self.assertEqual(child.stdout.readline().strip(), "recorded")

        with mock.patch.object(lifecycle.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(lifecycle.time, "sleep", finish_record), \
                redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as cm:
            lifecycle.acquire_lock(self.run_dir, "loser")
        self.assertEqual(cm.exception.code, 3)
        self.assertGreater(clock[0], 0)
        self.assertIn("is locked by `kai route x`", err.getvalue())
        self.assertTrue(lifecycle.read_lock(self.run_dir)["live"])
        with mock.patch.object(lifecycle.time, "sleep", side_effect=AssertionError("known holder must not wait")), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            lifecycle.acquire_lock(self.run_dir, "loser")
        self.assertEqual(cm.exception.code, 3)

    def test_wait_deadline_preserves_active_owner(self):
        self.holder()
        path = self.run_dir / ".kai-lock"
        before = path.read_bytes()
        clock = [0.0]

        def advance(delay):
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, 0.12 - clock[0])
            clock[0] += delay

        with mock.patch.object(lifecycle.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(lifecycle.time, "sleep", advance), \
                redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as cm:
            lifecycle.acquire_lock(self.run_dir, "waiting", wait_timeout=0.12)
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(clock[0], 0.12)
        self.assertIn("kai route x", err.getvalue())
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(lifecycle.read_lock(self.run_dir)["live"])
        self.assertFalse(lifecycle.holds_lock(self.run_dir))

    def test_cli_waits_for_owner_before_running_the_command(self):
        child = self.spawn(HOLDER.replace(
            "time.sleep(120)",
            "sys.stdin.readline(); lifecycle.release_lock(Path(sys.argv[2]))"), self.run_dir)
        self.assertEqual(child.stdout.readline().strip(), "locked")
        clock = [0.0]

        def release_owner(delay):
            clock[0] += delay
            child.stdin.write("release\n")
            child.stdin.flush()
            self.assertEqual(child.wait(timeout=10), 0)

        with mock.patch.object(lifecycle, "time", wraps=time, monotonic=lambda: clock[0], sleep=release_owner):
            code, data, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "r",
                                  "--wait-lock", "1")
        self.assertEqual(code, 0, err)
        self.assertEqual(data["status"], "PASS")
        self.assertGreater(clock[0], 0)
        self.assertFalse((self.run_dir / ".kai-lock").exists())

    def test_invalid_wait_timeout_has_no_lock_side_effect(self):
        for timeout in (-1, float("inf"), float("-inf"), float("nan")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                lifecycle.acquire_lock(self.run_dir, "invalid", wait_timeout=timeout)
            self.assertFalse((self.run_dir / ".kai-lock").exists())
            self.assertFalse(lifecycle.holds_lock(self.run_dir))

    def test_wait_refuses_linked_lock_without_writing_target(self):
        target = self.root / "target"
        target.write_bytes(b"preserve")
        os.link(target, self.run_dir / ".kai-lock")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            lifecycle.acquire_lock(self.run_dir, "unsafe", wait_timeout=1)
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(target.read_bytes(), b"preserve")
        self.assertFalse(lifecycle.holds_lock(self.run_dir))

    @unittest.skipUnless(sys.platform == "linux", "POSIX release unlinks a still-open file")
    def test_release_between_open_and_stat_retries_on_a_new_descriptor(self):
        path = self.run_dir / lifecycle.LOCK_NAME
        path.touch()
        real_open = os.open
        released = False

        def open_during_release(*args, **kwargs):
            nonlocal released
            fd = real_open(*args, **kwargs)
            if not released and Path(args[0]) == path:
                path.unlink()
                released = True
            return fd

        with mock.patch.object(lifecycle.os, "open", open_during_release):
            with lifecycle.run_lock(self.run_dir, "next", wait_timeout=1):
                self.assertTrue(released)
                self.assertEqual(lifecycle.read_lock(self.run_dir)["command"], "next")
        self.assertFalse(path.exists())

    @unittest.skipUnless(sys.platform == "linux", "POSIX release unlinks a still-open file")
    def test_release_does_not_unlink_a_different_file(self):
        path = self.run_dir / lifecycle.LOCK_NAME
        with lifecycle.run_lock(self.run_dir, "original"):
            path.unlink()
            path.write_bytes(b"another owner")
        self.assertEqual(path.read_bytes(), b"another owner")

    def test_interrupted_lock_record_write_releases_descriptor(self):
        with mock.patch.object(lifecycle.os, "write", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                lifecycle.acquire_lock(self.run_dir, "interrupted")
        self.assertFalse(lifecycle.holds_lock(self.run_dir))
        with lifecycle.run_lock(self.run_dir, "recovered"):
            self.assertTrue(lifecycle.holds_lock(self.run_dir))

    def test_record_without_os_lock_is_not_live(self):
        sleeper = self.spawn("import time; time.sleep(120)")  # running, but holding no lock
        (self.run_dir / ".kai-lock").write_text(json.dumps({
            "pid": sleeper.pid, "command": "kai route x", "started": "2026-10-29T00:00:00"}), encoding="utf-8")
        self.assertFalse(lifecycle.read_lock(self.run_dir)["live"])
        code, _, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "r")
        self.assertEqual(code, 0, err)

    def test_racing_acquirers_never_both_succeed(self):
        for stale in (False, True):
            with self.subTest(stale_lock_file=stale):
                if stale:  # a crashed holder's record: every racer sees the same stale lock
                    (self.run_dir / ".kai-lock").write_text(json.dumps({"pid": 999999, "command": "kai crashed"}))
                start = time.time() + 2.0
                racers = [self.spawn(RACER, self.run_dir, start) for _ in range(6)]
                deadline = time.time() + 30
                while sum(r.poll() is not None for r in racers) < len(racers) - 1 and time.time() < deadline:
                    time.sleep(0.1)
                running = [r for r in racers if r.poll() is None]
                errs = {r: r.stderr.read() for r in racers if r.poll() is not None}
                self.assertEqual(len(running), 1, list(errs.values()))
                self.assertEqual(running[0].stdout.readline().strip(), "acquired")
                for r, text in errs.items():
                    self.assertEqual(r.returncode, 3, text)
                    self.assertIn("is locked by `kai racer`", text)
                rec = lifecycle.read_lock(self.run_dir)
                self.assertEqual((rec["command"], rec["live"]), ("kai racer", True))
                running[0].kill()
                running[0].wait()

    def test_read_lock_tolerates_busy_and_malformed_records(self):
        path = self.run_dir / ".kai-lock"
        for content, note in ((b"[1, 2]", "not a JSON object"), (b"\xff\xfe junk", "unreadable"),
                              (b'{"pid": ', "not valid JSON")):
            with self.subTest(content=content):
                path.write_bytes(content)
                rec = lifecycle.read_lock(self.run_dir)
                self.assertFalse(rec["live"])
                self.assertIn(note, rec["note"])
        path.write_bytes(b"")
        self.assertIsNone(lifecycle.read_lock(self.run_dir))  # a released lock's empty file
        path.write_text(json.dumps({"pid": 1}))
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("being deleted")):
            self.assertIn("unreadable", lifecycle.read_lock(self.run_dir)["note"])
        real_open, calls = os.open, []

        def busy_once(*args, **kw):  # Windows: the file is being deleted by a releasing holder
            calls.append(args)
            if len(calls) == 1:
                raise PermissionError("delete pending")
            return real_open(*args, **kw)
        with mock.patch.object(lifecycle.os, "open", busy_once):
            self.assertFalse(lifecycle.read_lock(self.run_dir)["live"])
        self.assertEqual(len(calls), 2)

    def test_lock_held_during_command(self):
        seen = {}

        def probe(a):
            seen["lock"] = lifecycle.read_lock(self.run_dir)
            return 0
        with mock.patch.object(cli, "cmd_diff", probe):  # main() binds command functions when it builds the parser
            code, _, err = kai("diff", self.run_dir)
        self.assertEqual(code, 0, err)
        self.assertTrue(seen["lock"]["live"])
        self.assertEqual(seen["lock"]["pid"], os.getpid())
        self.assertEqual(seen["lock"]["command"], f"kai diff {self.run_dir}")
        self.assertFalse((self.run_dir / ".kai-lock").exists())


class CloseTest(Base):
    def setUp(self):
        super().setUp()
        r = self.run_dir = self.new_run()
        w = r / "work" / "p"
        (w / "p.kicad_sch").write_text("(kicad_sch edited)")
        (w / "new.kicad_sym").write_text("(sym)")
        (w / "datasheets").mkdir()
        (w / "datasheets" / "X1.pdf").write_bytes(b"%PDF-1.4 x1")
        (w / "datasheets" / "manifest.json").write_text('{"components": {}}')
        (w / "p-backups").mkdir()
        (w / "p-backups" / "p.zip").write_text("z")
        (w / "_autosave-p.kicad_sch").write_text("a")
        (w / "fp-info-cache").write_text("c")
        for rel in ("analysis/deep_review.json", "analysis/deep_review.parts/power.json",
                    "analysis/helpers/calc.py", "review/placement.md", "candidates/c1/p.kicad_pcb",
                    "snapshots/001/p.kicad_pcb", "scratch/keep-me/result.json", "scratch/junk.txt",
                    "logs/erc.log"):
            (r / rel).parent.mkdir(parents=True, exist_ok=True)
            (r / rel).write_text(rel)
        (r / "reports").mkdir(exist_ok=True)
        (r / "reports" / "final.json").write_text(json.dumps({"verdict": {"status": "PASS", "reasons": []}}))
        self.name = r.name

    def test_close_archives_verifies_and_deletes(self):
        (self.archive / self.name).mkdir(parents=True)
        (self.archive / self.name / "existing.txt").write_text("keep")
        code, out, err = kai("close", self.run_dir, "--status", "done", "--reason", "finished",
                             "--keep", "scratch/keep-me")
        self.assertEqual(code, 0, err)
        dest = self.archive / f"{self.name}-2"
        self.assertEqual(Path(out["archive"]), dest)
        self.assertEqual((self.archive / self.name / "existing.txt").read_text(), "keep")  # never overwritten
        self.assertFalse(self.run_dir.exists())
        self.assertIn("rollback", out["rollback"])
        for rel in ("project/p/p.kicad_pro", "project/p/p.kicad_pcb", "project/p/new.kicad_sym",
                    "records/run.json", "records/journal.jsonl", "records/source-manifest.json",
                    "records/source-listing.json", "records/profile-notes.md", "records/reports/final.json",
                    "records/review/placement.md", "records/analysis/deep_review.json",
                    "records/analysis/deep_review.parts/power.json", "records/analysis/helpers/calc.py",
                    "evidence/datasheets/X1.pdf", "evidence/datasheets/manifest.json",
                    "kept/scratch/keep-me/result.json", "changes.json", "close.json"):
            self.assertTrue((dest / rel).is_file(), rel)
        self.assertEqual((dest / "project/p/p.kicad_sch").read_text(), "(kicad_sch edited)")
        for rel in ("project/p/datasheets", "project/p/p-backups", "project/p/_autosave-p.kicad_sch",
                    "project/p/fp-info-cache", "candidates", "snapshots", "kept/scratch/junk.txt"):
            self.assertFalse((dest / rel).exists(), rel)
        changes = json.loads((dest / "changes.json").read_text(encoding="utf-8"))
        self.assertEqual(changes["changed"], ["p/p.kicad_sch"])
        self.assertEqual(changes["added"], ["p/datasheets/X1.pdf", "p/datasheets/manifest.json",
                                            "p/new.kicad_sym"])
        self.assertEqual(changes["deleted"], [])
        rec = json.loads((dest / "close.json").read_text(encoding="utf-8"))
        self.assertEqual((rec["status"], rec["reason"], rec["gate"]["status"], rec["final_verdict"]["status"]),
                         ("done", "finished", "UNSET", "PASS"))
        files = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
        self.assertEqual(sorted(rec["files"]), [f for f in files if f != "close.json"])
        for rel, digest in rec["files"].items():
            self.assertEqual(sha256_file(dest / rel), digest, rel)
        self.assertIn("candidates", out["not_archived"])
        self.assertIn("snapshots", out["not_archived"])

    def test_read_only_cache_and_evidence_links_stay_read_only(self):
        cache = self.root / "cache"
        cache.mkdir()
        (cache / "X1.pdf").write_bytes(b"%PDF-1.4 cached")
        (cache / "X1.pdf").chmod(stat.S_IREAD)
        run_pdf = self.run_dir / "work" / "p" / "datasheets" / "X1.pdf"
        run_pdf.unlink()
        os.link(cache / "X1.pdf", run_pdf)  # what schematic._link_datasheet leaves in a run
        other = self.new_run("other")  # another run linking the same cache file
        (other / "work" / "p" / "datasheets").mkdir()
        os.link(cache / "X1.pdf", other / "work" / "p" / "datasheets" / "X1.pdf")
        code, out, err = kai("close", self.run_dir, "--status", "done")
        self.assertEqual(code, 0, err)
        self.assertFalse(self.run_dir.exists())
        evidence = Path(out["archive"]) / "evidence" / "datasheets" / "X1.pdf"
        self.assertTrue(os.path.samefile(evidence, cache / "X1.pdf"))
        for p in (cache / "X1.pdf", evidence, other / "work" / "p" / "datasheets" / "X1.pdf"):
            self.assertFalse(p.stat().st_mode & stat.S_IWRITE, p)
        self.assertEqual(evidence.read_bytes(), b"%PDF-1.4 cached")
        self.assertIsNone(core._active_run)  # nothing may recreate <run>/tmp/ after the delete

    def interrupt_delete(self):
        """Close with a delete that stops part-way (after snapshots/ is gone), like a file held open."""
        real = lifecycle.remove_tree

        def stopping(path, root, last=()):
            core.remove_tree(Path(path) / "snapshots", path)
            raise PermissionError(13, "file in use", str(Path(path) / "logs" / "erc.log"))
        with mock.patch.object(lifecycle, "remove_tree", stopping):
            code, out, err = kai("close", self.run_dir, "--status", "done", "--reason", "finished")
        self.assertIs(lifecycle.remove_tree, real)
        self.assertEqual(code, 1, err)
        self.assertTrue(out["verified"])
        self.assertFalse(out["run_deleted"])
        self.assertIn("again", out["delete_error"])
        self.assertFalse((self.run_dir / "snapshots").exists())
        return Path(out["archive"])

    def test_interrupted_delete_is_finished_by_a_second_close(self):
        dest = self.interrupt_delete()
        closing = json.loads((self.run_dir / "run.json").read_text(encoding="utf-8"))["closing"]
        self.assertEqual((Path(closing["archive"]), closing["status"]), (dest, "done"))
        code, _, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "r")
        self.assertEqual(code, 3)
        self.assertIn("is being closed", err)
        code, data, _ = kai("status", self.run_dir)
        self.assertEqual(code, 0)
        code, ctx, _ = kai("start", self.pro)
        self.assertEqual(ctx["next_step"]["command"], f"kai close {self.name} --status done")
        code, out, err = kai("close", self.run_dir, "--status", "abandoned")
        self.assertEqual(code, 0, err)
        self.assertEqual((Path(out["archive"]), out["status"], out["run_deleted"]), (dest, "done", True))
        self.assertIn("status 'done' of the verified archive kept (asked: 'abandoned')", out["warnings"])
        self.assertFalse(self.run_dir.exists())
        self.assertEqual([p.name for p in self.archive.iterdir()], [dest.name])  # no second archive
        rec = json.loads((dest / "close.json").read_text(encoding="utf-8"))
        for rel, digest in rec["files"].items():
            self.assertEqual(sha256_file(dest / rel), digest, rel)

    def test_resume_refuses_an_archive_changed_since_verification(self):
        dest = self.interrupt_delete()
        (dest / "project" / "p" / "p.kicad_sch").chmod(stat.S_IWRITE | stat.S_IREAD)
        (dest / "project" / "p" / "p.kicad_sch").write_text("tampered")
        code, out, _ = kai("close", self.run_dir, "--status", "done")
        self.assertEqual(code, 1)
        self.assertIn("hash mismatch: project/p/p.kicad_sch", out["errors"])
        self.assertTrue((self.run_dir / "run.json").exists())
        self.assertTrue((self.run_dir / "work" / "p" / "p.kicad_sch").exists())
        meta = json.loads((self.run_dir / "run.json").read_text(encoding="utf-8"))
        meta["closing"]["archive"] = str(self.root)  # a pointer elsewhere is refused as well
        (self.run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        code, out, _ = kai("close", self.run_dir, "--status", "done")
        self.assertEqual(code, 1)
        self.assertIn("not a folder directly under", out["errors"][0])
        self.assertTrue(self.run_dir.exists())

    def test_tampered_layout_fields_block_close(self):
        good = json.loads((self.run_dir / "run.json").read_text(encoding="utf-8"))
        cases = [("copied_dirs", ["p", "../../src"]), ("copied_dirs", ["p", str(self.root / "src")]),
                 ("copied_dirs", "p"), ("copied_dirs", ["p", ".."]), ("project_rel_dir", "../.."),
                 ("project_rel_dir", str(self.root / "src" / "p")), ("project_name", "../../src/p/p")]
        for key, bad in cases:
            with self.subTest(**{key: bad}):
                (self.run_dir / "run.json").write_text(json.dumps({**good, key: bad}), encoding="utf-8")
                code, _, err = kai("close", self.run_dir, "--status", "done")
                self.assertEqual(code, 2)
                self.assertIn("its run.json is unusable", err)
                self.assertIn(key, err)
                self.assertTrue((self.run_dir / "work" / "p" / "p.kicad_pro").exists())
                self.assertFalse(self.archive.exists())  # refused before any archive folder
        (self.run_dir / "run.json").write_text(json.dumps(good), encoding="utf-8")
        (self.run_dir / "work").rename(self.root / "work-aside")
        code, out, _ = kai("close", self.run_dir, "--status", "done")
        self.assertEqual((code, out["errors"]), (1, ["work/ is missing"]))
        self.assertTrue(self.run_dir.exists())

    def test_work_file_missing_from_the_archive_blocks_deletion(self):
        real = lifecycle._build_archive
        for rel, error in (("project/p/new.kicad_sym", "work file not in the archive: work/p/new.kicad_sym"),
                           ("project/p/p.kicad_pro", "project file p.kicad_pro is not in the archive"),
                           ("evidence/datasheets/X1.pdf", "work file not in the archive: work/p/datasheets/X1.pdf")):
            with self.subTest(dropped=rel):
                def dropping(run, dest, keeps):  # a consistent archive (hashes match) that lacks one work file
                    hashes, links = real(run, dest, keeps)
                    core.remove_file(dest / rel)
                    del hashes[rel]
                    return hashes, links
                with mock.patch.object(lifecycle, "_build_archive", dropping):
                    code, out, _ = kai("close", self.run_dir, "--status", "done")
                self.assertEqual(code, 1)
                self.assertIn(error, "\n".join(out["errors"]))
                self.assertTrue((self.run_dir / "run.json").exists())
                self.assertNotIn("closing", json.loads((self.run_dir / "run.json").read_text(encoding="utf-8")))

    def test_links_in_records_work_and_keep_are_skipped_and_listed(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "secret.txt").write_text("not part of the run")
        junction(elsewhere, self.run_dir / "review" / "outside")
        junction(elsewhere, self.run_dir / "analysis" / "outside")
        junction(elsewhere, self.run_dir / "scratch" / "keep-me" / "inner")
        junction(elsewhere, self.run_dir / "work" / "p" / "linked")
        junction(self.run_dir / "scratch" / "keep-me", self.run_dir / "scratch" / "alias")  # target inside the run
        code, _out, err = kai("close", self.run_dir, "--status", "done", "--keep", "scratch/keep-me")
        self.assertEqual(code, 2)  # the tree scan refuses the run as it is, before anything is archived
        for rel in ("review/outside", "analysis/outside", "scratch/keep-me/inner", "work/p/linked", "scratch/alias"):
            self.assertIn(f"{rel} is a link or junction", err)
        self.assertFalse(self.archive.exists())
        # links planted after every check (the resolve and close's own re-scan) are still skipped and listed
        with mock.patch.object(lifecycle, "layout_errors", lambda run_dir, meta: []), \
                mock.patch.object(runmod, "layout_errors", lambda run_dir, meta: []):
            with redirect_stderr(io.StringIO()) as kerr, self.assertRaises(SystemExit):
                lifecycle._keep_path(Run(self.run_dir), "scratch/alias")  # a junction, even one inside the run
            self.assertIn("reached through a link or junction", kerr.getvalue())
            code, out, err = kai("close", self.run_dir, "--status", "done", "--keep", "scratch/keep-me",
                                 "--keep", str(self.run_dir / "scratch" / "keep-me"))  # the same path twice: once
        self.assertEqual(code, 0, err)
        self.assertEqual(out["kept"], [str(self.run_dir / "scratch" / "keep-me")])
        self.assertEqual(out["links_skipped"], ["analysis/outside", "review/outside", "scratch/keep-me/inner",
                                                "work/p/linked"])
        dest = Path(out["archive"])
        self.assertTrue((dest / "kept" / "scratch" / "keep-me" / "result.json").is_file())
        self.assertFalse([p for p in dest.rglob("*") if p.name == "secret.txt" or core.is_link(p)])
        self.assertEqual(json.loads((dest / "close.json").read_text(encoding="utf-8"))["links_skipped"],
                         out["links_skipped"])
        self.assertFalse(self.run_dir.exists())
        self.assertEqual((elsewhere / "secret.txt").read_text(), "not part of the run")  # junctions not traversed

    def test_hash_mismatch_keeps_the_run(self):
        real = lifecycle._copy_file

        def corrupting(src, dst):
            real(src, dst)
            if Path(dst).name == "p.kicad_sch":
                with open(dst, "ab") as fh:
                    fh.write(b"bitrot")
        with mock.patch.object(lifecycle, "_copy_file", corrupting):
            code, out, err = kai("close", self.run_dir, "--status", "abandoned")
        self.assertEqual(code, 1, err)
        self.assertEqual(out["closed"], False)
        self.assertIn("hash mismatch: project/p/p.kicad_sch", out["errors"])
        self.assertTrue((self.run_dir / "run.json").exists())
        self.assertTrue((self.run_dir / "snapshots" / "001" / "p.kicad_pcb").exists())
        self.assertTrue((self.run_dir / "original" / "p" / "p.kicad_pro").exists())
        self.assertTrue((Path(out["archive"]) / "close-failed.json").exists())
        events = [json.loads(ln)["event"] for ln in (self.run_dir / "journal.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1], "close-failed")
        self.assertFalse((self.run_dir / ".kai-lock").exists())

    def test_copy_error_keeps_the_run(self):
        def failing(src, dst):
            raise OSError("disk full")
        with mock.patch.object(lifecycle, "_copy_file", failing):
            code, out, _ = kai("close", self.run_dir, "--status", "blocked")
        self.assertEqual(code, 1)
        self.assertIn("OSError: disk full", out["errors"])
        self.assertTrue(self.run_dir.exists())

    def test_keep_outside_run_rejected(self):
        outside = self.root / "outside.txt"
        outside.write_text("x")
        code, _, err = kai("close", self.run_dir, "--status", "done", "--keep", outside)
        self.assertEqual(code, 2)
        self.assertIn("outside the run", err)
        self.assertTrue(self.run_dir.exists())
        self.assertFalse(self.archive.exists())
        code, _, err = kai("close", self.run_dir, "--status", "done", "--keep", self.run_dir)
        self.assertEqual(code, 2)
        self.assertTrue(self.run_dir.exists())

    def test_keep_link_leaving_run_rejected(self):
        target = self.root / "elsewhere"
        target.mkdir()
        link = self.run_dir / "scratch" / "link"
        if os.name == "nt":  # a junction needs no symlink privilege
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
        code, _, err = kai("close", self.run_dir, "--status", "done", "--keep", link)
        self.assertEqual(code, 2)
        self.assertIn("scratch/link is a link or junction", err)  # the tree scan, at resolve
        self.assertFalse(self.archive.exists())
        with mock.patch.object(runmod, "layout_errors", lambda run_dir, meta: []):  # planted after the check
            with redirect_stderr(io.StringIO()) as kerr, self.assertRaises(SystemExit):
                lifecycle._keep_path(Run(self.run_dir), str(link))
        self.assertIn("outside the run", kerr.getvalue())

    def test_link_or_copy(self):
        src = self.root / "a.pdf"
        src.write_bytes(b"pdf")
        lifecycle._link_or_copy(src, self.root / "b.pdf")
        self.assertTrue(os.path.samefile(src, self.root / "b.pdf"))
        with mock.patch.object(lifecycle.os, "link", side_effect=OSError("cross-device")):
            lifecycle._link_or_copy(src, self.root / "c.pdf")
        self.assertFalse(os.path.samefile(src, self.root / "c.pdf"))
        self.assertEqual((self.root / "c.pdf").read_bytes(), b"pdf")

    def make_exports(self) -> dict:
        """<run>/exports/<label>/... as kai export writes it; returns {archive-relative path: SHA-256}."""
        ex = self.run_dir / "exports" / "fab-v1"
        (ex / "gerbers").mkdir(parents=True)
        (ex / "gerbers" / "p-F_Cu.gbr").write_text("G04 front copper*")
        (ex / "p-bom.csv").write_text("Ref,Value\nR1,10k\n")
        (ex / "manifest.json").write_text(json.dumps({"label": "fab-v1", "files": ["gerbers/p-F_Cu.gbr"]}))
        return {f"exports/{p.relative_to(self.run_dir / 'exports').as_posix()}": sha256_file(p)
                for p in ex.rglob("*") if p.is_file()}

    def test_exports_are_archived_and_verified_links_not_followed(self):
        expected = self.make_exports()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "secret.txt").write_text("not part of the run")
        junction(elsewhere, self.run_dir / "exports" / "fab-v1" / "outside")
        code, out, err = kai("close", self.run_dir, "--status", "done")
        self.assertEqual(code, 2)  # the tree scan refuses the run before anything is archived
        self.assertIn("exports/fab-v1/outside is a link or junction", err)
        self.assertFalse(self.archive.exists())
        with mock.patch.object(lifecycle, "layout_errors", lambda run_dir, meta: []), \
                mock.patch.object(runmod, "layout_errors", lambda run_dir, meta: []):  # planted after the checks
            code, out, err = kai("close", self.run_dir, "--status", "done")
        self.assertEqual(code, 0, err)
        dest = Path(out["archive"])
        rec = json.loads((dest / "close.json").read_text(encoding="utf-8"))
        self.assertEqual({k: v for k, v in rec["files"].items() if k.startswith("exports/")}, expected)
        for rel, digest in expected.items():
            self.assertEqual(sha256_file(dest / rel), digest, rel)
        self.assertEqual(out["links_skipped"], ["exports/fab-v1/outside"])
        self.assertFalse((dest / "exports" / "fab-v1" / "outside").exists())
        self.assertNotIn("exports", out["not_archived"])
        self.assertFalse(self.run_dir.exists())
        self.assertEqual((elsewhere / "secret.txt").read_text(), "not part of the run")

    def test_export_hash_mismatch_keeps_the_run(self):
        self.make_exports()
        real = lifecycle._copy_file

        def corrupting(src, dst):
            real(src, dst)
            if Path(dst).name == "manifest.json" and "exports" in Path(dst).parts:
                with open(dst, "ab") as fh:
                    fh.write(b" ")
        with mock.patch.object(lifecycle, "_copy_file", corrupting):
            code, out, err = kai("close", self.run_dir, "--status", "done")
        self.assertEqual(code, 1, err)
        self.assertEqual(out["errors"], ["hash mismatch: exports/fab-v1/manifest.json"])
        self.assertTrue((self.run_dir / "exports" / "fab-v1" / "manifest.json").exists())
        self.assertTrue((self.run_dir / "run.json").exists())

    def test_close_copies_when_hard_links_fail(self):
        # A data root on another drive than the datasheet cache leaves read-only copies in the run; an archive
        # on another volume (e.g. archive/ a junction to another drive) cannot hard-link them either.
        pdf = self.run_dir / "work" / "p" / "datasheets" / "X1.pdf"
        pdf.chmod(stat.S_IREAD)
        with mock.patch.object(lifecycle.os, "link", side_effect=OSError(errno.EXDEV, "cross-device link")) as link:
            code, out, err = kai("close", self.run_dir, "--status", "done")
        self.assertEqual(code, 0, err)
        self.assertTrue(link.called)
        self.assertFalse(self.run_dir.exists())
        evidence = Path(out["archive"]) / "evidence" / "datasheets" / "X1.pdf"
        self.assertEqual((evidence.read_bytes(), evidence.stat().st_nlink), (b"%PDF-1.4 x1", 1))


class DataRootTest(unittest.TestCase):
    def test_sources_in_order(self):
        wb = core.WORKBENCH
        elsewhere = Path(tempfile.gettempdir(), "kai-data")
        with tempfile.TemporaryDirectory() as td:
            fresh_wb = Path(td) / "fresh-wb"
            fresh_wb.mkdir()
            with mock.patch.object(core, "WORKBENCH", fresh_wb):
                self.assertEqual(
                    core._data_root({}, {}),
                    (core._default_user_data_root(), "default (user data directory)"),
                )
            legacy_wb = Path(td) / "legacy-wb"
            (legacy_wb / "runs").mkdir(parents=True)
            with mock.patch.object(core, "WORKBENCH", legacy_wb):
                self.assertEqual(
                    core._data_root({}, {}),
                    (legacy_wb, "legacy checkout (in-repo runs/archive detected)"),
                )
        self.assertEqual(core._data_root({"KAI_DATA_ROOT": str(elsewhere)}, {"data_root": "other"}),
                         (elsewhere, "KAI_DATA_ROOT"))
        with self.assertRaises(SystemExit):  # inside the workbench, where git would see the runs
            core._data_root({"KAI_DATA_ROOT": ""}, {"data_root": "data"})
        self.assertEqual(core._data_root({"KAI_DATA_ROOT": ""}, {"data_root": str(wb)}),
                         (wb, "kai.settings.json data_root"))
        self.assertEqual(core._data_root({}, {"data_root": "../kai-data"})[0], wb.parent / "kai-data")
        self.assertEqual(core._data_root({}, {"data_root": "~/kai"})[0], Path.home() / "kai")
        self.assertEqual((core.RUNS, core.ARCHIVE), (core.DATA_ROOT / "runs", core.DATA_ROOT / "archive"))
        self.assertIs(lifecycle.ARCHIVE, core.ARCHIVE)  # defined once, in core
        info = core.data_root_info()
        self.assertEqual((info["path"], info["runs"], info["archive"]),
                         (str(core.DATA_ROOT), str(core.RUNS), str(core.ARCHIVE)))

    def test_relocated_runs_archive(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name)
        data, src = root / "data", root / "src" / "p"
        src.mkdir(parents=True)
        for name, text in (("p.kicad_pro", "{}"), ("p.kicad_sch", "(kicad_sch)"), ("p.kicad_pcb", "(kicad_pcb)")):
            (src / name).write_text(text)
        script = (
            "import argparse, json, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from kai import core, lifecycle, project, run as runmod\n"
            "out = {'root': [str(core.DATA_ROOT), core.DATA_ROOT_FROM, core.data_root_info()],\n"
            "       'modules': [str(m) for m in (core.RUNS, runmod.RUNS, project.RUNS, lifecycle.RUNS,\n"
            "                                    core.ARCHIVE, lifecycle.ARCHIVE)]}\n"
            "project.tool_versions = lambda: {}\n"
            "project.source_git_state = lambda path: None\n"
            "project._git_toplevel = lambda path: None\n"
            "printed = []\n"
            "lifecycle.print_json = printed.append\n"
            "lifecycle.cmd_start(argparse.Namespace(project=sys.argv[2], name='dr', profile='default', new=True))\n"
            "run_dir = Path(printed[-1]['run'])\n"
            "out['run'] = str(run_dir)\n"
            "code = lifecycle.cmd_close(argparse.Namespace(run=run_dir.name, status='abandoned', reason='', keep=[]))\n"
            "out['close'] = [code, printed[-1]]\n"
            "print(json.dumps(out))\n")
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(SCRIPTS), str(src / "p.kicad_pro")],
                           env={**os.environ, "KAI_DATA_ROOT": str(data)}, capture_output=True, text=True,
                           encoding="utf-8", timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual((Path(got["root"][0]), got["root"][1]), (data, "KAI_DATA_ROOT"))
        self.assertFalse(got["root"][2]["exists"])  # read before the first run created it
        self.assertEqual([Path(m) for m in got["modules"]], [data / "runs"] * 4 + [data / "archive"] * 2)
        run_dir = Path(got["run"])
        self.assertEqual(run_dir.parent, data / "runs")
        code, closed = got["close"]
        self.assertEqual((code, closed["closed"], Path(closed["archive"])), (0, True, data / "archive" / run_dir.name))
        self.assertTrue((data / "archive" / run_dir.name / "project" / "p" / "p.kicad_pro").is_file())
        self.assertFalse(run_dir.exists())
        self.assertFalse((core.WORKBENCH / "runs" / run_dir.name).exists())
        self.assertFalse((core.WORKBENCH / "archive" / run_dir.name).exists())


class FinalVerdictTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name, "run")
        for target in ("work", "original"):
            (self.dir / target / "p").mkdir(parents=True)
            (self.dir / target / "p" / "p.kicad_pcb").write_text("(kicad_pcb)")
        (self.dir / "run.json").write_text(json.dumps({
            "name": "t", "project_rel_dir": "p", "project_name": "p", "copied_dirs": ["p"], "source_project": "x",
            "created": "2026-10-29T00:00:00", "gate": {"status": "CONDITIONAL", "reason": "r", "at": None}}))
        (self.dir / "critical-nets.json").write_text('{"nets": {}}')
        self.erc_errors, self.drc = 0, {"by_severity": {}, "by_type": {}, "excluded_by_type": {}, "unconnected_count": 0,
                                        "parity_count": 0, "ignored_checks": [], "parity": []}
        self.integrity, self.widths, self.source = {"ok": True, "issues": []}, [], True
        erc = lambda run, target, force=False: {"by_severity": {"error": self.erc_errors} if self.erc_errors  # noqa
                                                else {}, "settings": {"sha256": "s"}}
        for name, fn in (("run_erc", erc), ("run_netlist", lambda *a, **k: None),
                         ("_netlist_diff", lambda run: {"pins_changed": {}, "components_changed": {}}),
                         ("board_facts", lambda *a: {"footprints": [], "zones": []}), ("run_drc", lambda *a: self.drc),
                         ("integrity", lambda *a: self.integrity), ("critical_set", lambda run: set()),
                         ("compute_metrics", lambda *a: {"totals": {}, "netclass_width_violations": self.widths,
                                                         "per_net": {}}),
                         ("verify_source", lambda run: {"source_unchanged": self.source, "added": ["p/x.txt"]}),
                         # acceptance.rule_effect runs a strict DRC with each side's rules; not for these fixtures
                         ("rule_effect", lambda *a, **k: {"skipped": "not run in this unit test", "relaxed": []})):
            p = mock.patch.object(report, name, fn)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(runmod, "RUNS", Path(t.name))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(core.set_active_run, None)

    def final(self):
        code, out, err = kai("final", self.dir)
        return code, json.loads((self.dir / "reports" / "final.json").read_text(encoding="utf-8"))

    def test_pass_exits_zero_gate_separate(self):
        code, res = self.final()
        self.assertEqual(code, 0)
        self.assertEqual(res["verdict"], {"status": "PASS", "reasons": [], "notes": []})
        self.assertEqual(res["gate"]["status"], "CONDITIONAL")
        self.assertEqual(res["source_added"], ["p/x.txt"])
        events = [json.loads(ln) for ln in (self.dir / "journal.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1]["verdict"], "PASS")

    def test_critical_nets_never_classified_are_a_note(self):
        self.assertEqual(self.final()[1]["critical_nets"], {})
        self.assertEqual(kai("status", self.dir)[1]["critical_nets"], [])
        (self.dir / "critical-nets.json").unlink()
        code, res = self.final()
        self.assertEqual((code, res["verdict"]["status"], res["critical_nets"]), (0, "PASS", None))
        self.assertIn("never classified", res["verdict"]["notes"][0])
        kai("report", self.dir)
        self.assertIn("- critical nets were never classified",
                      (self.dir / "reports/REPORT.md").read_text(encoding="utf-8"))
        shown = kai("status", self.dir)[1]
        self.assertEqual(shown["critical_nets"], None)
        self.assertIn("never classified", shown["critical_nets_notice"])

    def test_long_details_are_counted_on_stdout_and_whole_in_the_report(self):
        issues = [{"type": "footprint_moved", "ref": f"R{n}"} for n in range(500)]
        self.integrity = {"ok": False, "issues": issues}
        self.drc["by_type"] = {f"check {n}": n for n in range(30)}
        with mock.patch.object(report, "work_files", lambda run: {}), \
                mock.patch.object(report, "final_verdict", lambda res: {
                    "status": "FAIL", "reasons": [f"reason {n}" for n in range(30)], "notes": []}):
            code, shown, err = kai("final", self.dir)
        path = self.dir / "reports" / "final.json"
        stored = core.read_json(path)
        self.assertEqual((code, stored["pcb_integrity_vs_original"]["issues"]), (1, issues), err)
        self.assertEqual(shown["pcb_integrity_vs_original"],
                         {"ok": False, "issues": {"count": 500, "first": issues[:5]}})
        self.assertEqual((shown["at"], shown["verdict"], shown["drc_final"]["by_type"], Path(shown["report"])),
                         (stored["at"], stored["verdict"], self.drc["by_type"], path))
        self.assertEqual(set(shown) - set(stored), {"report"})
        self.assertFalse(set(stored) - set(shown))

    def test_each_failure_exits_one(self):
        cases = [("erc_errors", 2, "work ERC errors: 2"), ("source", False, "source project changed"),
                 ("widths", [{"net": "N"}], "legacy netclass width evaluation requires reevaluation")]
        for attr, value, reason in cases:
            with self.subTest(attr=attr):
                saved = getattr(self, attr)
                setattr(self, attr, value)
                code, res = self.final()
                setattr(self, attr, saved)
                self.assertEqual(code, 1)
                self.assertEqual(res["verdict"]["status"], "FAIL")
                self.assertTrue(any(r.startswith(reason) for r in res["verdict"]["reasons"]), res["verdict"])
        for key, value, reason in (("by_severity", {"error": 3}, "DRC errors: 3"),
                                   ("unconnected_count", 4, "unconnected items: 4"),
                                   ("parity_count", 1, "schematic parity issues: 1")):
            with self.subTest(drc=key):
                saved = self.drc[key]
                self.drc[key] = value
                code, res = self.final()
                self.drc[key] = saved
                self.assertEqual(code, 1)
                self.assertIn(reason, res["verdict"]["reasons"])

    def test_approved_changes_vs_original_are_notes_not_failures(self):
        self.integrity = {"ok": False, "issues": [
            {"type": "footprint_moved", "ref": "U1"}, {"type": "footprint_moved", "ref": "U2"},
            {"type": "existing_copper_removed", "nets": {"A": 3, "B": 1}}]}
        code, res = self.final()
        self.assertEqual(code, 0)
        self.assertEqual((res["verdict"]["status"], res["verdict"]["reasons"]), ("PASS", []))
        self.assertEqual(res["pcb_integrity_vs_original"], self.integrity)  # still recorded
        (note,) = res["verdict"]["notes"]
        self.assertIn("existing_copper_removed 1 (2 nets), footprint_moved 2", note)
        self.assertIn("journaled kai changes", note)

    def write_pro(self, target, erc=None, rules=None, dru=None):
        d = self.dir / target / "p"
        (d / "p.kicad_pro").write_text(json.dumps({
            "erc": {"rule_severities": erc or {}},
            "board": {"design_settings": {"rules": rules or {}}}}), encoding="utf-8")
        if dru is not None:
            (d / "p.kicad_dru").write_text(dru, encoding="utf-8")

    def test_custom_rules_that_ignore_their_check_are_listed(self):
        for target in ("original", "work"):
            self.write_pro(target, dru='(version 1)\n(rule "q" (constraint edge_clearance (min 1mm)) (severity ignore))\n')
        code, res = self.final()
        self.assertEqual((code, res["drc_final"]["ignoring_custom_rules"]), (0, ["q: edge_clearance"]))
        kai("report", self.dir)
        self.assertIn("Custom rules with severity ignore (silent in strict DRC too): `['q: edge_clearance']`",
                      (self.dir / "reports/REPORT.md").read_text(encoding="utf-8"))

    def test_rule_relaxation_vs_original_fails(self):
        self.write_pro("original", {"pin_not_connected": "error"}, {"min_clearance": 0.2})
        self.write_pro("work", {"pin_not_connected": "ignore"}, {"min_clearance": 0.1})
        code, res = self.final()
        self.assertEqual(code, 1)
        self.assertEqual(res["verdict"]["reasons"], [
            "rule relaxed vs original: ERC severity pin_not_connected: error -> ignore",
            "rule relaxed vs original: DRC board rule min_clearance: 0.2 -> 0.1"])
        self.assertEqual(res["rule_changes_vs_original"]["relaxed"], [
            "ERC severity pin_not_connected: error -> ignore", "DRC board rule min_clearance: 0.2 -> 0.1"])

    def test_rule_tightening_and_custom_rules_are_notes(self):
        self.write_pro("original", {"pin_not_connected": "warning"}, {"min_clearance": 0.2})
        self.write_pro("work", {"pin_not_connected": "error"}, {"min_clearance": 0.25},
                       dru='(version 1)\n(rule "hv" (constraint clearance (min 1mm)))\n')
        code, res = self.final()
        self.assertEqual(code, 0)
        self.assertEqual((res["verdict"]["status"], res["verdict"]["reasons"]), ("PASS", []))
        notes = res["verdict"]["notes"]
        self.assertIn("rule changed vs original (for review, not a relaxation): "
                      "ERC severity pin_not_connected: warning -> error", notes)
        self.assertIn("rule changed vs original (for review, not a relaxation): "
                      "DRC board rule min_clearance: 0.2 -> 0.25", notes)
        self.assertTrue(any(".kicad_dru custom rule hv added" in n for n in notes), notes)
        kai("report", self.dir)
        text = (self.dir / "reports" / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("**Final verdict: PASS**", text)
        self.assertIn("Notes (informational, never FAIL): 4", text)
        self.assertIn("- rule changed vs original (for review, not a relaxation): ERC severity", text)

    def test_missing_work_pcb_fails(self):
        (self.dir / "work" / "p" / "p.kicad_pcb").unlink()
        code, res = self.final()
        self.assertEqual(code, 1)
        self.assertTrue(res["work_pcb_missing"])
        self.assertTrue(any(r.startswith("work PCB missing") for r in res["verdict"]["reasons"]), res["verdict"])
        meta = json.loads((self.dir / "run.json").read_text())
        meta["work_pcb_sha256"] = "0" * 64  # a recorded PCB that is gone was changed outside kai
        (self.dir / "run.json").write_text(json.dumps(meta))
        code, res = self.final()
        self.assertIn("work PCB changed outside kai", res["verdict"]["reasons"])
        (self.dir / "original" / "p" / "p.kicad_pcb").unlink()  # no board anywhere: nothing missing
        meta.pop("work_pcb_sha256")
        (self.dir / "run.json").write_text(json.dumps(meta))
        code, res = self.final()
        self.assertEqual((code, res["work_pcb_missing"]), (0, False))

    def test_unreadable_rule_file_fails(self):
        self.write_pro("original", {"pin_not_connected": "error"})
        (self.dir / "work" / "p" / "p.kicad_pro").write_text('{"erc": []}', encoding="utf-8")
        code, res = self.final()
        self.assertEqual(code, 1)
        reason = f"cannot read rule file {self.dir.resolve() / 'work' / 'p' / 'p.kicad_pro'}: erc is an array, " \
                 "expected an object"
        self.assertIn(reason, res["verdict"]["reasons"])
        self.assertFalse([r for r in res["verdict"]["reasons"] if r.startswith("rule relaxed vs original: cannot")])

    def test_pcb_changed_outside_kai_fails(self):
        meta = json.loads((self.dir / "run.json").read_text())
        meta["work_pcb_sha256"] = "0" * 64
        (self.dir / "run.json").write_text(json.dumps(meta))
        code, res = self.final()
        self.assertEqual(code, 1)
        self.assertIn("work PCB changed outside kai", res["verdict"]["reasons"])

    def test_report_shows_verdict(self):
        self.drc["unconnected_count"] = 2
        self.final()
        code, out, err = kai("report", self.dir)
        self.assertEqual(code, 0, err)
        text = (self.dir / "reports" / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("**Final verdict: FAIL**", text)
        self.assertIn("- unconnected items: 2", text)
        self.assertIn("`p/x.txt`", text)


if __name__ == "__main__":
    unittest.main()
