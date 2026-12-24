"""Source-apply contract on isolated synthetic originals, never the user's designs."""
import ctypes
import contextlib
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import core, library, lifecycle, project, report, source_apply
from kai import run as runmod
from kai.run import Run
from test_lifecycle import kai, junction
from test_library import symbol, symbol_lib
from test_boundary import SCH


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextlib.contextmanager
def native_publication(callback):
    """Call `callback(Path(bare destination name))` just before each FileRenameInformation the guard issues."""
    load = ctypes.WinDLL
    def intercepted(*args, **kwargs):
        dll = load(*args, **kwargs)
        if not str(args[0]).lower().startswith("ntdll"):
            return dll
        publish = dll.NtSetInformationFile
        publish.restype = ctypes.c_long
        publish.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int)
        class Rename(ctypes.Structure):
            _fields_ = [("replace", ctypes.c_ubyte), ("root", ctypes.c_void_p),
                        ("length", ctypes.c_ulong), ("name", ctypes.c_wchar * 1)]
        def call(handle, status, info, size, info_class):
            if info_class == 10:
                header = ctypes.cast(info, ctypes.POINTER(Rename)).contents
                name = ctypes.wstring_at(ctypes.addressof(header) + Rename.name.offset, header.length // 2)
                callback(Path(name))
            return publish(handle, status, info, size, info_class)
        dll.NtSetInformationFile = call
        return dll
    with mock.patch.object(ctypes, "WinDLL", intercepted):
        yield


class SourceApplyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runs, self.archive = self.root / "runs", self.root / "archive"
        for patch in (mock.patch.object(runmod, "RUNS", self.runs),
                      mock.patch.object(project, "RUNS", self.runs),
                      mock.patch.object(lifecycle, "RUNS", self.runs),
                      mock.patch.object(lifecycle, "ARCHIVE", self.archive)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, None)

    def fixture(self, kind="project", schematic=None, extra=None):
        folder = "p" if kind == "project" else "Lib"
        source = self.root / "src" / folder
        source.mkdir(parents=True)
        content = {"p.kicad_pro": "{}", "p.kicad_sch": schematic or "(kicad_sch)"} if kind == "project" else {
            "a.kicad_sym": symbol_lib(symbol("A"))}
        content.update(extra or {})
        for name, text in content.items():
            (source / name).write_text(text, encoding="utf-8")
        path = self.runs / kind
        for tree in ("work", "original"):
            shutil.copytree(source, path / tree / folder)
        meta = {"kind": kind, "name": kind, "copied_dirs": [folder], "source_root": str(source.parent),
                "profile": {"_chain": ["default"], "design_policy": "provisional"}}
        if kind == "project":
            meta.update(project_rel_dir=folder, project_name="p", source_project=str(source / "p.kicad_pro"))
        else:
            meta.update(source_library=str(source), library_name=folder)
        (path / "run.json").write_text(json.dumps(meta))
        (path / "source-manifest.json").write_text(json.dumps([
            {"rel": f"{folder}/{name}", "source": str(source / name), "sha256": digest(source / name)}
            for name in content]))
        (path / "source-listing.json").write_text(json.dumps({
            "dirs": [folder], "paths": [f"{folder}/{name}" for name in content]}))
        self.run = Run(path)
        self.source = source
        self.rel = f"{folder}/" + ("p.kicad_sch" if kind == "project" else "a.kicad_sym")
        self.work = self.run.tree() / self.rel
        changed = schematic.replace('(paper "A4")', '(paper "A3")') if schematic else "(kicad_sch changed)"
        self.work.write_text(changed if kind == "project" else symbol_lib(symbol("A"), symbol("B")), encoding="utf-8")
        self.checked()

    def checked(self, status="PASS", **extra):
        snapshot = {p.relative_to(self.run.tree()).as_posix(): digest(p)
                    for p in self.run.tree().rglob("*") if p.is_file()}
        core.write_json(self.run.reports / "final.json", {
            "source_apply_work_files": snapshot, "source_apply_work_stable": True,
            "at": uuid.uuid4().hex, "verdict": {"status": status, "reasons": [], "notes": []}, **extra})
        if self.run.kind == "library":
            core.write_json(self.run.reports / "libcheck.json", {"clean": True, "references": {}})

    def apply(self, *files, options=()):
        return kai("source-apply", self.run.path, *(files or (self.rel,)),
                   "--approval", "Apply exactly these reviewed synthetic files", *options)

    def test_project_and_library_apply_back_up_current_bytes(self):
        for kind in ("project", "library"):
            with self.subTest(kind=kind):
                self.fixture(kind)
                old = (self.source / self.work.name).read_bytes()
                manifest = (self.run.path / "source-manifest.json").read_bytes()
                code, result, err = self.apply()
                self.assertEqual((code, result["status"]), (0, "applied"), err)
                entry = result["files"][0]
                self.assertEqual(Path(entry["backup"]).read_bytes(), old)
                self.assertEqual(Path(entry["destination"]).read_bytes(), self.work.read_bytes())
                self.assertEqual((self.run.tree("original") / self.rel).read_bytes(), old)
                self.assertEqual((self.run.path / "source-manifest.json").read_bytes(), manifest)
                self.assertEqual(digest(Path(entry["backup"])), entry["before_sha256"])
                self.assertTrue(result["checks_after"]["source_acceptable"])
                self.assertFalse(result["checks_after"]["source_unchanged"])

    def test_dry_run_is_write_free(self):
        self.fixture()
        def state():
            return {str(p.relative_to(self.root)): (p.is_dir(), None if p.is_dir() else digest(p), p.stat().st_mtime_ns)
                    for p in self.root.rglob("*")}
        before = state()
        code, result, _ = self.apply(options=("--dry-run",))
        self.assertEqual(code, 0, result)
        self.assertTrue(result["dry_run"])
        self.assertEqual(state(), before)
        self.assertEqual([c["rel"] for c in result["impact"]["changes"]], [self.rel])
        plan = result["plan_sha256"]
        with mock.patch("kai.impact.preview", side_effect=SystemExit(2)):  # a failed preview is not a clean one
            code, result, _ = self.apply(options=("--dry-run",))
        self.assertEqual((code, result["plan_sha256"], result["impact"]["complete"]), (0, plan, False))

    def test_the_printed_record_names_the_final_and_the_stored_one_holds_it(self):
        self.fixture()
        self.checked("FAIL", details=["x" * 100] * 1000)
        risk = ("--accept-final-fail", "Known synthetic failure")
        path = self.run.reports / "final.json"
        final = core.read_json(path)
        expected = source_apply.plan_apply(self.run, [self.rel], "Apply exactly these reviewed synthetic files",
                                           risk[1])
        code, plan, _ = self.apply(options=(*risk, "--dry-run"))
        self.assertEqual((code, plan["plan_sha256"]), (0, expected["plan_sha256"]))
        code, done, _ = self.apply(options=(*risk, "--plan", plan["plan_sha256"]))
        self.assertEqual((code, done["status"]), (0, "applied"))
        for shown in (plan, done):
            checks = shown["checks_before"]
            self.assertEqual(checks["final"],
                             {"at": final["at"], "verdict": final["verdict"], "source_acceptable": None})
            self.assertEqual((checks["final_sha256"], Path(checks["final_file"])), (digest(path), path))
            self.assertLess(len(json.dumps(shown)), 20000)
        stored = core.read_json(Path(done["record"]))
        self.assertEqual(stored["checks_before"]["final"], final)
        self.assertEqual({k: v for k, v in stored.items() if k != "checks_before"},
                         {k: v for k, v in done.items() if k != "checks_before"})

    def test_backup_race_stops_without_overwriting_external_change(self):
        self.fixture()
        destination = self.source / self.work.name
        original_copy = shutil.copyfileobj
        def racing_copy(src, dst, *args):
            original_copy(src, dst, *args)
            if str(dst.name).endswith(self.rel.replace("/", os.sep)):
                destination.write_text("external edit after backup read")
        with mock.patch.object(source_apply.shutil, "copyfileobj", racing_copy):
            code, result, _ = self.apply()
        self.assertEqual((code, result["status"]), (1, "failed"))
        self.assertIn("changed", result["error"])
        self.assertEqual(destination.read_text(), "external edit after backup read")
        self.assertEqual(Path(result["files"][0]["backup"]).read_text(), "(kicad_sch)")

    def test_work_changed_since_final_is_refused(self):
        self.fixture()
        self.work.write_text("not checked")
        code, result, _ = self.apply()
        self.assertEqual((code, result["status"]), (1, "refused"))
        self.assertFalse((self.run.path / "scratch" / "source-apply").exists())

    def test_link_junction_and_hardlink_destinations_are_refused(self):
        for kind in ("junction", "hardlink"):
            with self.subTest(kind=kind):
                self.fixture("project" if kind == "junction" else "library")
                if kind == "junction":
                    moved = self.source.with_name("moved")
                    self.source.rename(moved)
                    junction(moved, self.source)
                else:
                    os.link(self.source / self.work.name, self.source / "alias")
                code, result, _ = self.apply()
                self.assertEqual((code, result["status"]), (1, "refused"))
                self.assertIn("link", result["error"])

    def test_kicad_lock_refuses_apply(self):
        self.fixture()
        (self.source / "~p.lck").write_text("KiCad editing")
        code, result, _ = self.apply()
        self.assertEqual((code, result["status"]), (1, "refused"))
        self.assertIn("KiCad lock", result["error"])

    def test_new_file_with_new_parent_is_approved_but_extra_file_is_not(self):
        self.fixture()
        rel = "p/new.pretty/new.kicad_mod"
        new = self.run.tree() / rel
        new.parent.mkdir()
        new.write_text('(footprint "new")')
        self.checked()
        code, result, _ = self.apply(rel)
        self.assertEqual(code, 0, result)
        self.assertIsNone(result["files"][0]["backup"])
        self.assertEqual((self.source / "new.pretty" / new.name).read_bytes(), new.read_bytes())
        self.assertTrue(project.verify_source(self.run)["source_acceptable"])
        (self.source / "new.pretty" / "external.txt").write_text("unapproved")
        self.assertFalse(project.verify_source(self.run)["source_acceptable"])

    def test_paths_are_exact_checked_work_files(self):
        self.fixture()
        for path in ("p", "p/*", "../original/p/p.kicad_sch", str(self.source / "p.kicad_sch"),
                     "other/x", "p/missing", str(self.run.tree() / "p" / ".." / "p" / "p.kicad_sch")):
            with self.subTest(path=path):
                code, result, _ = self.apply(path)
                self.assertEqual((code, result["status"]), (1, "refused"))

    def test_partial_failure_restores_only_unchanged_applied_files(self):
        for external in (False, True):
            with self.subTest(external=external):
                self.fixture("library" if external else "project")
                second = self.run.tree() / self.run.meta["copied_dirs"][0] / "second.txt"
                second.write_text("new second file")
                self.checked()
                dest = self.source / self.work.name
                before = dest.read_bytes()
                def fail_publish(destination):
                    if destination.name == "second.txt":
                        if external:
                            dest.write_text("external after first replacement")
                        raise OSError("injected second-file publish failure")
                with native_publication(fail_publish):
                    code, result, _ = self.apply(self.rel, second.relative_to(self.run.tree()).as_posix())
                self.assertEqual((code, result["status"]), (1, "failed"))
                first = result["files"][0]
                if external:
                    self.assertIn("externally changed", first["restore_error"])
                    self.assertEqual(dest.read_text(), "external after first replacement")
                else:
                    self.assertEqual(first["state"], "restored")
                    self.assertEqual(dest.read_bytes(), before)
                self.assertFalse((self.source / "second.txt").exists())
                released = self.source.with_name(f"{self.source.name}-released")
                self.source.rename(released)
                released.rename(self.source)
                renamed = dest.with_name("released-file")
                dest.rename(renamed)
                renamed.rename(dest)

    def test_final_classifies_approved_and_unapproved_changes(self):
        self.fixture()
        code, result, _ = self.apply()
        self.assertEqual(code, 0, result)
        source = project.verify_source(self.run)
        res = {**source, "erc_work": {"by_severity": {}}}
        self.assertEqual(report.final_verdict(res)["status"], "PASS")
        self.assertEqual(len(source["approved_source_applies"]), 1)
        (self.source / "p.kicad_sch").write_text("unapproved afterwards")
        source = project.verify_source(self.run)
        self.assertEqual(report.final_verdict({**source, "erc_work": {"by_severity": {}}})["status"], "FAIL")
        self.assertEqual(source["approved_source_applies"], [])

    def test_record_write_failure_reports_rollback_and_retains_backup(self):
        self.fixture()
        destination = self.source / self.work.name
        before = destination.read_bytes()
        replace = core.replace_file
        failed = False
        def fail_record(src, dst, *args, **kwargs):
            nonlocal failed
            if Path(dst).name == "record.json" and (failed or destination.read_bytes() != before):
                failed = True
                raise OSError("record storage unavailable")
            return replace(src, dst, *args, **kwargs)
        with mock.patch.object(core, "replace_file", fail_record):
            code, result, _ = self.apply()
        self.assertEqual((code, result["status"]), (1, "failed"))
        self.assertEqual(result["record_write_error"], "record storage unavailable")
        self.assertIn("source_apply_work_files", result["checks_before"]["final"])  # no file has it: printed whole
        self.assertEqual(result["files"][0]["state"], "restored")
        self.assertEqual(destination.read_bytes(), before)
        self.assertEqual(Path(result["files"][0]["backup"]).read_bytes(), before)
        moved = self.source.parent.with_name("released-source-root")
        self.source.parent.rename(moved)
        moved.rename(self.source.parent)

    @unittest.skipUnless(core.KICAD_CLI.exists(), "KiCad CLI required for library final load check")
    def test_library_final_uses_approval_without_hiding_design_checks(self):
        self.fixture("library")
        code, result, _ = self.apply()
        self.assertEqual(code, 0, result)
        code, final, err = kai("final", self.run.path)
        self.assertEqual((code, final["verdict"]["status"]), (0, "PASS"), err)
        self.assertFalse(final["source_unchanged"])
        self.assertEqual(len(final["approved_source_applies"]), 1)
        (self.source / self.work.name).write_text("unapproved")
        code, final, _ = kai("final", self.run.path)
        self.assertEqual((code, final["verdict"]["status"]), (1, "FAIL"))

    @unittest.skipUnless(core.KICAD_CLI.exists(), "KiCad CLI required for ERC local-state regression")
    def test_final_hashes_kicad_created_local_state_without_false_failure(self):
        self.fixture(schematic=SCH)
        code, final, err = kai("final", self.run.path)
        self.assertEqual((code, final["verdict"]["status"]), (0, "PASS"), err)
        self.assertTrue(final["source_apply_work_stable"])
        self.assertEqual(final["source_apply_work_files"],
                         {p.relative_to(self.run.tree()).as_posix(): digest(p)
                          for p in self.run.tree().rglob("*") if p.is_file()})
        code, result, _ = self.apply()
        self.assertEqual(code, 0, result)

    @unittest.skipUnless(core.KICAD_CLI.exists(), "KiCad CLI required for linked datasheet compatibility")
    def test_final_allows_linked_evidence_but_apply_refuses_it(self):
        self.fixture(schematic=SCH)
        evidence = self.root / "cached.pdf"
        evidence.write_bytes(b"read-only cached datasheet")
        copy = self.run.tree() / "p/datasheets/cached.pdf"
        copy.parent.mkdir()
        os.link(evidence, copy)
        code, final, err = kai("final", self.run.path)
        self.assertEqual((code, final["verdict"]["status"]), (0, "PASS"), err)
        code, result, _ = self.apply("p/datasheets/cached.pdf")
        self.assertEqual((code, result["status"]), (1, "refused"))
        self.assertIn("hard link", result["error"])
        self.assertFalse((self.source / "datasheets/cached.pdf").exists())

    def test_backup_tampering_never_authorizes_source_change(self):
        self.fixture()
        _, result, _ = self.apply()
        Path(result["files"][0]["backup"]).write_text("tampered backup")
        source = project.verify_source(self.run)
        self.assertFalse(source["source_acceptable"])
        self.assertIn("backup", source["source_apply_record_errors"][0]["reason"])

    def state(self, code):
        """source_state of `kai verify-source`, whose exit code stays the literal comparison."""
        got, out, err = kai("verify-source", self.run.path)
        self.assertEqual((got, out["source_unchanged"]), (code, code == 0), err)
        self.assertEqual(out["source_acceptable"], out["source_state"] in ("identical", "approved_changes"))
        self.assertEqual(core.read_json(self.run.reports / "source-check.json")["source_state"], out["source_state"])
        return out["source_state"], out["meaning"]

    def test_verify_source_tells_identical_approved_drift_and_unverifiable_apart(self):
        self.fixture(extra={"other.txt": "as copied"})
        self.assertEqual(self.state(0)[0], "identical")
        _, result, _ = self.apply()
        state, meaning = self.state(1)
        self.assertEqual(state, "approved_changes")
        self.assertIn("exit 1 only says", meaning)
        (self.source / "other.txt").write_text("unexpected")  # mixed with the approved change
        state, meaning = self.state(1)
        self.assertEqual(state, "drift")
        self.assertIn("unapproved_source_changes", meaning)
        (self.source / "other.txt").write_text("as copied")
        self.assertEqual(self.state(1)[0], "approved_changes")
        (self.source / self.work.name).write_text("later edit")
        self.assertEqual(self.state(1)[0], "drift")
        (self.source / self.work.name).write_bytes(self.work.read_bytes())
        backup = Path(result["files"][0]["backup"])
        saved = backup.read_bytes()
        backup.write_text("tampered backup")  # the only record of this change proves nothing now
        state, meaning = self.state(1)
        self.assertEqual(state, "unverifiable")
        self.assertIn("source_apply_record_errors", meaning)
        (self.source / "other.txt").write_text("unexpected")  # no record names this one: certain drift
        self.assertEqual(self.state(1)[0], "drift")
        (self.source / "other.txt").write_text("as copied")
        Path(result["record"]).write_text("{", encoding="utf-8")
        self.assertEqual(self.state(1)[0], "unverifiable")
        core.write_json(Path(result["record"]), {**result, "checks_before": {"final": 1}})
        self.assertEqual(self.state(1)[0], "unverifiable")
        backup.write_bytes(saved)
        (self.source / self.work.name).unlink()  # no apply removes a file
        self.assertEqual(self.state(1)[0], "drift")

    def test_added_files_leave_exit_0_and_are_still_told_apart(self):
        self.fixture()
        rel = "p/new.pretty/new.kicad_mod"
        new = self.run.tree() / rel
        new.parent.mkdir()
        new.write_text('(footprint "new")')
        self.checked()
        code, result, _ = self.apply(rel)
        self.assertEqual(code, 0, result)
        state, meaning = self.state(0)
        self.assertEqual((state, "exit 1" in meaning), ("approved_changes", False))
        record = Path(result["record"])
        saved = record.read_bytes()
        record.write_text("[]", encoding="utf-8")
        self.assertEqual(self.state(0)[0], "unverifiable")  # with the new folder the record accounts for
        record.write_bytes(saved)
        (self.source / "extra.kicad_sch").write_text("(kicad_sch)")
        self.assertEqual(self.state(0)[0], "drift")

    def test_a_damaged_baseline_cannot_verify_the_source(self):
        self.fixture()
        self.apply()
        original = self.run.tree("original") / self.rel
        saved = original.read_bytes()
        original.write_text("changed")
        state, meaning = self.state(1)
        self.assertEqual((state, "original" in meaning), ("unverifiable", True))
        original.write_bytes(saved)
        self.assertEqual(self.state(1)[0], "approved_changes")
        manifest = self.run.path / "source-manifest.json"
        saved = manifest.read_bytes()
        manifest.write_text("{}")
        state, meaning = self.state(1)
        self.assertEqual((state, "manifest_problems" in meaning), ("unverifiable", True))
        manifest.write_bytes(saved)
        (self.run.path / "source-listing.json").unlink()
        self.assertEqual(self.state(1)[0], "unverifiable")

    def test_an_attempt_that_was_rolled_back_excuses_no_change(self):
        self.fixture()

        def fail(destination):
            raise OSError("injected publish failure")
        with native_publication(fail):
            self.assertEqual(self.apply()[0], 1)
        self.assertEqual(self.state(0)[0], "identical")
        (self.source / self.work.name).write_text("later edit")
        self.assertEqual(self.state(1)[0], "drift")

    def test_manual_record_formats_are_normalized_and_verified(self):
        for kind in ("project", "library"):
            with self.subTest(kind=kind):
                self.fixture(kind)
                _, result, _ = self.apply()
                e, checks = result["files"][0], core.read_json(Path(result["record"]))["checks_before"]
                if kind == "library":
                    manual = {"authorization": {"user_answer": "apply library"}, "source": e["destination"],
                              "copy": e["copy"], "backup": e["backup"], "checks_before": checks,
                              "source_before_sha256": e["before_sha256"].upper(),
                              "backup_sha256": e["backup_sha256"].upper(), "copy_sha256": e["copy_sha256"].upper(),
                              "apply": {"matches_copy": True, "destination_after_sha256": e["after_sha256"].upper()}}
                else:
                    manual = {"authorization": {"user_message": "apply project"}, "checks_before": checks,
                              "apply": {"complete": True}, "files": [{
                                  "destination": e["destination"], "copy": e["copy"], "backup": e["backup"],
                                  "backup_sha256": e["backup_sha256"], "copy_sha256": e["copy_sha256"],
                                  "destination_before_sha256": e["before_sha256"],
                                  "destination_after_sha256": e["after_sha256"]}]}
                core.write_json(Path(result["record"]), manual)
                source = project.verify_source(self.run)
                self.assertTrue(source["source_acceptable"], source)
                self.assertEqual(len(source["approved_source_applies"]), 1)
                manual["checks_before"] = {"load": "ok"}
                core.write_json(Path(result["record"]), manual)
                source = project.verify_source(self.run)
                self.assertFalse(source["source_acceptable"])
                self.assertIn("checked-final snapshot", source["source_apply_record_errors"][0]["reason"])

    def test_failed_final_requires_risk_decision_but_rules_cannot_be_overridden(self):
        self.fixture()
        self.checked("FAIL")
        self.assertEqual(self.apply()[0], 1)
        self.assertEqual(self.apply(options=("--accept-final-fail", "accept existing ERC errors"))[0], 0)
        self.work.write_text("another change")
        self.checked("FAIL", rule_changes_vs_original={"relaxed": ["clearance"]})
        code, result, _ = self.apply(options=("--accept-final-fail", "accept"))
        self.assertEqual(code, 1)
        self.assertIn("rule relaxation", result["error"])

    def test_close_automatically_preserves_backups_and_records(self):
        self.fixture()
        _, result, _ = self.apply()
        record = Path(result["record"])
        backup = Path(result["files"][0]["backup"])
        expected = {p.relative_to(self.run.path).as_posix(): p.read_bytes() for p in (record, backup)}
        code, closed, err = kai("close", self.run.path, "--status", "abandoned")
        self.assertEqual((code, closed["closed"]), (0, True), err)
        self.assertFalse(self.run.path.exists())
        for path, data in expected.items():
            self.assertEqual((Path(closed["archive"]) / "kept" / path).read_bytes(), data)

    @unittest.skipUnless(os.name == "nt", "Windows directory sharing/junction regression")
    def test_parent_swap_cannot_publish_into_unrelated_victim(self):
        self.fixture()
        victim = self.root / "victim"
        victim.mkdir()
        target = victim / self.work.name
        target.write_bytes(b"unrelated victim")
        moved = self.source.with_name("held-source")
        attempted = []
        replace = os.replace

        def attack():
            attempted.append(True)
            try:
                self.source.rename(moved)
            except PermissionError:
                return
            for temp in moved.glob(".*.tmp"):
                shutil.copyfile(temp, victim / temp.name)
            junction(victim, self.source)

        def race_replace(src, dst, *args, **kwargs):
            if Path(dst) == self.source / self.work.name:
                attack()
            return replace(src, dst, *args, **kwargs)

        try:
            with mock.patch.object(os, "replace", race_replace), native_publication(lambda name: attack()):
                code, result, _ = self.apply()
            self.assertTrue(attempted, "the attack must reach the publication boundary")
            self.assertEqual(target.read_bytes(), b"unrelated victim")
            self.assertEqual((code, result["status"]), (0, "applied"), result)
        finally:
            if moved.exists():
                os.rmdir(self.source)
                moved.rename(self.source)
        self.source.rename(moved)
        moved.rename(self.source)  # no directory handle survives success
        renamed = self.source / "renamed"
        (self.source / self.work.name).rename(renamed)
        renamed.rename(self.source / self.work.name)  # no staged/destination handle survives success

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 alias regression")
    def test_short_name_collision_refuses_without_touching_long_name(self):
        self.fixture()
        source = self.source / self.work.name
        before = source.read_bytes()
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        short_name = k32.GetShortPathNameW
        short_name.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong)
        short_name.restype = ctypes.c_ulong
        size = short_name(str(source), None, 0)
        self.assertGreater(size, 0, ctypes.get_last_error())
        buffer = ctypes.create_unicode_buffer(size)
        self.assertGreater(short_name(str(source), buffer, size), 0, ctypes.get_last_error())
        alias = Path(buffer.value).name
        if alias.casefold() == source.name.casefold():
            self.skipTest("test volume does not generate an 8.3 short name for this file")
        self.work.unlink()
        alias_work = self.work.with_name(alias)
        alias_work.write_text("only this new work entry was approved")
        self.checked()
        code, result, _ = self.apply(f"p/{alias}")
        self.assertEqual((code, result["status"]), (1, "refused"), result)
        self.assertTrue(source.exists())
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse((self.run.path / "scratch/source-apply").exists())

    def test_project_manager_lock_refuses_dry_run_and_apply(self):
        self.fixture()
        original = (self.source / self.work.name).read_bytes()
        (self.source / "~p.kicad_pro.lck").write_text("KiCad project manager")
        for options in (("--dry-run",), ()):
            with self.subTest(options=options):
                code, result, _ = self.apply(options=options)
                self.assertEqual((code, result["status"]), (1, "refused"), result)
                self.assertIn("~p.kicad_pro.lck", result["error"])
                self.assertEqual((self.source / self.work.name).read_bytes(), original)
                self.assertFalse((self.run.path / "scratch/source-apply").exists())

    @unittest.skipUnless(core.KICAD_CLI.exists(), "KiCad CLI required for checked-final record regression")
    def test_native_record_claims_cannot_override_checked_final_snapshot(self):
        self.fixture("library")
        code, applied, _ = self.apply()
        self.assertEqual(code, 0, applied)
        source = self.source / self.work.name
        source.write_text(symbol_lib(symbol("UNREVIEWED")), encoding="utf-8")
        record = Path(applied["record"])
        data = json.loads(record.read_text(encoding="utf-8"))
        data["files"][0]["copy_sha256"] = data["files"][0]["after_sha256"] = digest(source)
        core.write_json(record, data)
        code, final, err = kai("final", self.run.path)
        self.assertEqual((code, final["verdict"]["status"]), (1, "FAIL"), err)
        self.assertEqual(final["approved_source_applies"], [])
        self.assertTrue(final["source_apply_record_errors"])

    def test_new_file_rollback_releases_handles(self):
        self.fixture()
        for name in ("first.txt", "second.txt"):
            (self.work.parent / name).write_text(name)
        self.checked()
        def fail_second(destination):
            if destination.name == "second.txt":
                raise OSError("injected publish error")
        with native_publication(fail_second):
            code, result, _ = self.apply("p/first.txt", "p/second.txt")
        self.assertEqual((code, result["status"]), (1, "failed"), result)
        self.assertEqual(result["files"][0]["state"], "restored")
        self.assertFalse((self.source / "first.txt").exists())
        self.assertFalse((self.source / "second.txt").exists())
        moved = self.source.with_name("released")
        self.source.rename(moved)
        moved.rename(self.source)

    @unittest.skipUnless(os.name == "nt", "Windows directory handle cleanup")
    def test_guard_releases_ancestors_after_open_refusal(self):
        self.fixture()
        before = (self.source / self.work.name).read_bytes()
        refused, open_entry = [], source_apply._Publication._open
        def refuse_directory(guard, root, name, *rest):
            if root is not None and name == self.source.name:
                refused.append(True)
                raise PermissionError(13, "injected directory open refusal", name)
            return open_entry(guard, root, name, *rest)
        with mock.patch.object(source_apply._Publication, "_open", refuse_directory):
            code, result, _ = self.apply()
        self.assertTrue(refused)
        self.assertEqual((code, result["status"]), (1, "failed"), result)
        self.assertEqual((self.source / self.work.name).read_bytes(), before)
        parent = self.source.parent
        moved = parent.with_name("released-parent")
        parent.rename(moved)
        moved.rename(parent)

    @unittest.skipUnless(os.name == "nt", "Windows directory sharing/junction regression")
    def test_parent_swap_between_pinning_and_staging_cannot_redirect_staging(self):
        self.fixture()
        victim = self.root / "victim"
        victim.mkdir()
        (victim / "keep.txt").write_bytes(b"unrelated victim")
        held, outcome = self.source.with_name("held-source"), []

        def swap_then_name():  # called after pinning, right before the staged file is created
            if not outcome:
                try:  # the reviewer's attack: the destination's parent renamed, a junction in its place
                    self.source.rename(held)
                except PermissionError:
                    outcome.append("refused while pinned")
                else:
                    junction(victim, self.source)
                    outcome.append("swapped")
            return uuid.uuid4()

        try:
            with mock.patch.object(source_apply, "uuid", mock.Mock(uuid4=swap_then_name)):
                code, result, _ = self.apply()
        finally:
            if held.exists():
                os.rmdir(self.source)
                held.rename(self.source)
        self.assertEqual(outcome, ["refused while pinned"])
        self.assertEqual({p.name: p.read_bytes() for p in victim.iterdir()}, {"keep.txt": b"unrelated victim"})
        record = json.loads(Path(result["record"]).read_text(encoding="utf-8"))
        self.assertEqual((code, result["status"], record["status"], [e["state"] for e in record["files"]]),
                         (0, "applied", "applied", ["applied"]))
        self.assertEqual((self.source / self.work.name).read_bytes(), self.work.read_bytes())

    @unittest.skipUnless(os.name == "nt", "Windows staged-file cleanup")
    def test_staged_file_is_removed_when_its_checks_fail(self):
        self.fixture()
        before = (self.source / self.work.name).read_bytes()
        final_path = source_apply._Publication._path

        def misplaced(guard, handle):  # the staged file's final-path check fails right after it is created
            path = final_path(guard, handle)
            return path + ".elsewhere" if ".kai-" in path else path

        with mock.patch.object(source_apply._Publication, "_path", misplaced):
            code, result, _ = self.apply()
        self.assertEqual((code, result["status"], result["files"][0]["state"]), (1, "failed", "planned"), result)
        self.assertEqual(sorted(p.name for p in self.source.iterdir()), ["p.kicad_pro", "p.kicad_sch"])
        self.assertEqual((self.source / self.work.name).read_bytes(), before)

    @unittest.skipUnless(os.name == "nt", "Windows created-folder cleanup")
    def test_failed_apply_removes_folders_it_created(self):
        self.fixture()
        new = self.run.tree() / "p/new.pretty/deep/new.kicad_mod"
        new.parent.mkdir(parents=True)
        new.write_text('(footprint "new")')
        self.checked()
        with mock.patch.object(source_apply, "_recheck", side_effect=ValueError("injected change after pinning")):
            code, result, _ = self.apply(new.relative_to(self.run.tree()).as_posix())
        self.assertEqual((code, result["status"], result["files"][0]["state"]), (1, "failed", "planned"), result)
        self.assertNotIn("created_folder_errors", result)
        self.assertFalse(os.path.lexists(self.source / "new.pretty"))

    def test_retargeted_record_mapping_is_rejected(self):
        self.fixture(extra={"alpha.txt": "old", "beta.txt": "old"})
        for name in ("alpha.txt", "beta.txt"):
            (self.work.parent / name).write_text("reviewed new bytes")
        self.checked()
        code, applied, _ = self.apply("p/alpha.txt")
        self.assertEqual(code, 0, applied)
        beta = self.source / "beta.txt"
        (self.source / "alpha.txt").write_text("old")  # Alpha restored from its backup,
        beta.write_text("reviewed new bytes")  # Beta changed outside kai to Alpha's reviewed bytes
        record = Path(applied["record"])
        data = json.loads(record.read_text(encoding="utf-8"))
        entry = data["files"][0]
        entry["rel"], entry["copy"], entry["destination"] = "p/beta.txt", str(self.work.parent / "beta.txt"), str(beta)
        core.write_json(record, data)
        source = project.verify_source(self.run)
        self.assertEqual(source["approved_source_applies"], [])
        self.assertIn(str(beta), source["unapproved_source_changes"])
        self.assertEqual([e["record"] for e in source["source_apply_record_errors"]], [str(record)])
        self.assertIn("p/beta.txt", source["source_apply_record_errors"][0]["reason"])
        self.assertEqual(report.final_verdict({**source, "erc_work": {"by_severity": {}}})["status"], "FAIL")

    def test_a_used_plan_stays_used_after_the_owner_restores_the_source(self):
        self.fixture()
        destination = self.source / self.work.name
        old = destination.read_bytes()
        plan = self.apply(options=("--dry-run",))[1]["plan_sha256"]
        self.assertEqual(self.apply(options=("--plan", plan))[0], 0)
        destination.write_bytes(old)  # the owner takes it back
        for options in (("--plan", plan), (), ("--dry-run",)):
            code, result, _ = self.apply(options=options)
            self.assertEqual((code, result["status"]), (1, "refused"))
            self.assertIn("this plan was used by", result["error"])
            self.assertEqual(destination.read_bytes(), old)
        self.checked()  # a new final is a new decision
        self.assertEqual(self.apply()[0], 0)

    def test_a_used_plan_is_not_valid_again_in_part_or_in_another_order(self):
        self.fixture(extra={"b.txt": "before"})
        second = self.work.with_name("b.txt")
        second.write_text("after", encoding="utf-8")
        self.checked()
        rel, other = self.rel, second.relative_to(self.run.tree()).as_posix()
        destinations = [self.source / self.work.name, self.source / "b.txt"]
        old = [p.read_bytes() for p in destinations]

        def publish(*files):
            return kai("source-apply", self.run.path, *files, "--approval", "Publish these")
        code, result, _ = publish(rel, other)
        self.assertEqual((code, result["status"]), (0, "applied"), result)
        for path, data in zip(destinations, old):  # the owner takes both back
            path.write_bytes(data)
        for files in ((other, rel), (rel,), (other,)):
            code, result, _ = publish(*files)
            self.assertEqual(code, 1, files)
            self.assertIn("this plan was used by", result["error"])

    def test_a_killed_publication_may_have_reached_the_source(self):
        self.fixture()
        code, failed, _ = kai("source-apply", self.run.path, self.rel, "--approval", "x", "--plan", "0" * 64)
        self.assertEqual(code, 1)
        with mock.patch.object(source_apply, "_recheck", side_effect=ValueError("transient")):
            record = Path(self.apply()[1]["record"])
        data = json.loads(record.read_text(encoding="utf-8"))
        for status, reached in (("preparing", False), ("backed-up", True), ("failed", False), ("applied", True)):
            core.write_json(record, {**data, "status": status, "files": [{**data["files"][0], "state": "planned"}]})
            self.assertEqual(source_apply.reached_source(record), reached, status)

    def test_the_plan_is_bound_to_the_approval_text(self):
        self.fixture()
        plan = self.apply(options=("--dry-run",))[1]["plan_sha256"]
        code, result, _ = kai("source-apply", self.run.path, self.rel, "--approval", "Something else", "--plan", plan)
        self.assertEqual((code, result["status"]), (1, "refused"))
        self.assertIn("--plan hash mismatch", result["error"])

    def test_retry_follows_the_state_an_earlier_attempt_left(self):
        self.fixture()
        with mock.patch.object(source_apply, "_recheck", side_effect=ValueError("transient")):
            code, failed, _ = self.apply()
        self.assertEqual((code, failed["status"]), (1, "failed"))
        record = Path(failed["record"])
        for damage in ({"state": "published"}, {"restore_error": "externally changed"}):
            data = json.loads(record.read_text(encoding="utf-8"))
            changed = {**data, "files": [{**data["files"][0], **damage}]}
            core.write_json(record, changed)
            self.assertIn("this plan was used by", self.apply()[1]["error"])
            core.write_json(record, data)
        manual = record.parent.parent / "manual" / "record.json"
        core.write_json(manual, {"source": "x", "apply": {}})  # a documented manual format carries no plan
        self.assertEqual(self.apply()[0], 0)  # everything was rolled back: the same plan may run
        core.write_text(record, "{broken")
        self.checked()
        self.work.write_text("(kicad_sch third)")
        self.checked()
        self.assertIn("cannot be read", self.apply()[1]["error"])

    def test_an_interrupted_publication_is_named_when_it_blocks(self):
        self.fixture()
        record = Path(self.apply()[1]["record"])
        data = json.loads(record.read_text(encoding="utf-8"))
        core.write_json(record, {k: v for k, v in data.items() if k != "checks_after"} | {"status": "backed-up"})
        self.work.write_text("(kicad_sch third)")
        self.checked()
        code, result, _ = self.apply()
        self.assertEqual(code, 1)
        self.assertIn(str(record), result["error"])

    def test_publications_of_two_runs_never_overlap(self):
        import threading
        from kai.job_process import machine_lock
        self.fixture()
        held, done = threading.Event(), threading.Event()

        def other():
            with machine_lock("kai-source-apply", "busy"):
                held.set()
                done.wait(30)
        thread = threading.Thread(target=other)
        thread.start()
        try:
            held.wait(10)
            from kai import job_process
            api = job_process._api()
            wait = api.WaitForSingleObject
            api.WaitForSingleObject = lambda handle, _ms: wait(handle, 0)
            with mock.patch.object(job_process, "_api", lambda: api):
                code, result, _ = self.apply()
        finally:
            done.set()
            thread.join()
        self.assertEqual((code, result["status"]), (1, "refused"))
        self.assertIn("another kai source-apply is publishing", result["error"])
        self.assertEqual(self.apply()[0], 0)

    def test_restore_to_initial_hash_a_b_a_mixed_and_tampered_evidence(self):
        # 1. Single-file A -> B -> A restore in the same run must produce zero source_apply_record_errors.
        self.fixture(extra={"alpha.txt": "bytes-A", "beta.txt": "beta-X"})
        work_alpha = self.work.parent / "alpha.txt"
        work_beta = self.work.parent / "beta.txt"
        work_alpha.write_text("bytes-B", encoding="utf-8")
        self.checked()
        code1, rec1, _ = self.apply("p/alpha.txt")
        self.assertEqual((code1, rec1["status"]), (0, "applied"), rec1)
        self.assertEqual((self.source / "alpha.txt").read_text(encoding="utf-8"), "bytes-B")

        # Restore alpha back to initial bytes-A via work/ + second source-apply.
        work_alpha.write_text("bytes-A", encoding="utf-8")
        self.checked()
        code2, rec2, _ = self.apply("p/alpha.txt")
        self.assertEqual((code2, rec2["status"]), (0, "applied"), rec2)
        self.assertEqual((self.source / "alpha.txt").read_text(encoding="utf-8"), "bytes-A")
        self.assertEqual(len(rec2["checks_after"]["approved_source_applies"]), 1)

        src = project.verify_source(self.run)
        self.assertTrue(src["source_unchanged"])
        self.assertTrue(src["source_acceptable"], src)
        self.assertEqual(src["source_apply_record_errors"], [])
        self.assertEqual(src["approved_source_applies"], [])
        self.assertEqual(report.final_verdict({**src, "erc_work": {"by_severity": {}}})["status"], "PASS")

        # 2. Mixed restore: alpha goes A -> B, then in one apply alpha returns B -> A while beta changes X -> Y.
        work_alpha.write_text("bytes-B", encoding="utf-8")
        self.checked()
        code3, rec3, _ = self.apply("p/alpha.txt")
        self.assertEqual((code3, rec3["status"]), (0, "applied"), rec3)

        work_alpha.write_text("bytes-A", encoding="utf-8")
        work_beta.write_text("beta-Y", encoding="utf-8")
        self.checked()
        code4, rec4, _ = self.apply("p/alpha.txt", "p/beta.txt")
        self.assertEqual((code4, rec4["status"]), (0, "applied"), rec4)
        self.assertEqual(len(rec4["checks_after"]["approved_source_applies"]), 2)

        src_mixed = project.verify_source(self.run)
        self.assertFalse(src_mixed["source_unchanged"])
        self.assertTrue(src_mixed["source_acceptable"], src_mixed)
        self.assertEqual(src_mixed["source_apply_record_errors"], [])
        self.assertEqual(len(src_mixed["approved_source_applies"]), 1)
        self.assertEqual(Path(src_mixed["approved_source_applies"][0]["path"]).name, "beta.txt")
        self.assertEqual(report.final_verdict({**src_mixed, "erc_work": {"by_severity": {}}})["status"], "PASS")

        # 3. Tampering: stripping the restore entry from checks_after.approved_source_applies MUST still be rejected.
        rec4_path = Path(rec4["record"])
        tampered = json.loads(rec4_path.read_text(encoding="utf-8"))
        tampered["checks_after"]["approved_source_applies"] = [
            item for item in tampered["checks_after"]["approved_source_applies"]
            if Path(item["path"]).name != "alpha.txt"
        ]
        core.write_json(rec4_path, tampered)
        src_bad = project.verify_source(self.run)
        self.assertFalse(src_bad["source_acceptable"])
        self.assertEqual([e["record"] for e in src_bad["source_apply_record_errors"]], [str(rec4_path)])
        self.assertIn("p/alpha.txt", src_bad["source_apply_record_errors"][0]["reason"])
