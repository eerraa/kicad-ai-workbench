"""Attribution of another run's publication and the successor run, on synthetic projects sharing one library."""
import json
import sys
import uuid
from argparse import Namespace
from pathlib import Path
from unittest import mock

from test_library import INSTALLED, symbol, symbol_lib, tree_state
from test_lifecycle import Base, kai
from kai import check_inputs, core, job_schema, library, lifecycle, project
from kai.run import Run


class SharedBase(Base):
    """Projects One, Two and Three beside the library folder Lib, whose symbols each of them copies."""

    def setUp(self):
        super().setUp()
        config = self.root / "config"
        config.mkdir()
        for p in (mock.patch.object(project, "_git_toplevel", lambda path: self.src),
                  mock.patch.object(library, "installed_formats", lambda run_dir: dict(INSTALLED)),
                  mock.patch.object(library, "USER_CONFIG", config)):
            p.start()
            self.addCleanup(p.stop)
        self.src = self.root / "src"
        self.lib = self.src / "Lib" / "a.kicad_sym"
        self.lib.parent.mkdir()
        self.lib.write_text(symbol_lib(symbol("A")), encoding="utf-8")
        for name in ("One", "Two", "Three"):
            folder = self.src / name
            folder.mkdir()
            (folder / f"{name}.kicad_pro").write_text("{}")
            (folder / f"{name}.kicad_sch").write_text('(kicad_sch (version 20250114) (symbol (lib_id "Lib:A")))')
            (folder / "sym-lib-table").write_text(
                '(sym_lib_table (lib (name "Lib") (type "KiCad") (uri "${KIPRJMOD}/../Lib/a.kicad_sym")))')

    def start(self, source, *options) -> Run:
        code, ctx, err = kai("start", source, "--new", "--profile", "default", *options)
        self.assertEqual(code, 0, err)
        return Run(Path(ctx["run"]))

    def project_run(self, name, *options) -> Run:
        return self.start(self.src / name / f"{name}.kicad_pro", "--name", name, *options)

    def checked(self, run, status="PASS"):
        """Stand-in for a finished `kai final`: the real source check with a given design verdict."""
        from kai.source_apply import work_snapshot
        source = project.verify_source(run)
        ok = status == "PASS" and source["source_acceptable"]
        final = {"at": uuid.uuid4().hex, "source_apply_work_files": work_snapshot(run),
                 "source_apply_work_stable": True, "source_acceptable": source["source_acceptable"],
                 "approved_source_applies": source["approved_source_applies"],
                 "external_libraries": check_inputs.external_libraries(run) if run.kind == "project" else {},
                 "verdict": {"status": "PASS" if ok else "FAIL", "reasons": [], "notes": []}}
        if run.kind == "library":
            final["work_digest"] = library.work_digest(run)
            core.write_json(run.reports / "libcheck.json", {"clean": True, "references": {},
                                                            "work_digest": final["work_digest"]})
        core.write_json(run.reports / "final.json", final)
        run.journal("final", verdict=final["verdict"]["status"])

    def edit(self, run, rel, text):
        (run.tree() / rel).write_text(text, encoding="utf-8")
        self.checked(run)

    def publish(self, run, *files, code=0):
        got, result, err = kai("source-apply", run.path, *files, "--approval", "Publish these synthetic files")
        self.assertEqual(got, code, (result, err))
        return result


class SuccessorTest(SharedBase):
    NEW = symbol_lib(symbol("A"), symbol("B"))

    def published(self):
        """One and Two exist; One has published the shared library."""
        one, two = self.project_run("One"), self.project_run("Two")
        self.edit(one, "Lib/a.kicad_sym", self.NEW)
        return one, two, self.publish(one, "Lib/a.kicad_sym")

    def test_attribution_names_the_record_and_changes_no_verdict(self):
        one, two, record = self.published()
        self.edit(two, "Lib/a.kicad_sym", self.NEW)  # even the same bytes stay unapproved here
        self.edit(two, "Two/Two.kicad_sch", "(kicad_sch changed)")
        code, out, _ = kai("verify-source", two.path)
        self.assertEqual((code, out["source_acceptable"], out["unapproved_source_changes"]),
                         (1, False, [str(self.lib)]))
        self.assertEqual(out["explained_external_applies"], [{
            "path": str(self.lib), "sha256": core.sha256_file(self.lib), "run": one.path.name,
            "record": record["record"], "record_sha256": core.sha256_file(Path(record["record"])),
            "work_matches_source": True}])
        self.assertEqual(core.read_json(two.reports / "final.json")["verdict"]["status"], "FAIL")
        core.write_json(two.reports / "final.json", {**core.read_json(two.reports / "final.json"),
                                                     "verdict": {"status": "PASS"}})
        self.assertIn(f"which approves nothing here: {self.lib}: {one.path.name}",
                      self.publish(two, "Two/Two.kicad_sch", code=1)["error"])
        self.assertNotIn("explained_external_applies", kai("verify-source", one.path)[1])

    def test_a_damaged_record_or_backup_explains_nothing(self):
        _, two, record = self.published()
        path = Path(record["record"])
        whole = path.read_bytes()
        backup = Path(record["files"][0]["backup"])
        for target, damaged in ((path, whole.replace(b'"status": "applied"', b'"status": "backed-up"')),
                                (path, whole.replace(b'"approval": "Publish', b'"approval": "", "x": "Publish')),
                                (backup, b"other bytes")):
            before = target.read_bytes()
            self.assertNotEqual(before, damaged)
            target.write_bytes(damaged)
            out = kai("verify-source", two.path)[1]
            self.assertEqual((out["source_acceptable"], out["explained_external_applies"]), (False, []))
            self.assertEqual(kai("start", self.src / "Two", "--new", "--successor-of", two.path.name,
                                 "--reason", "shared library")[0], 2)
            target.write_bytes(before)

    def test_an_earlier_publication_put_back_by_hand_is_not_explained(self):
        def explained(run):
            return kai("verify-source", run.path)[1]["explained_external_applies"]
        one, two, _ = self.published()
        first = self.lib.read_bytes()
        self.edit(one, "Lib/a.kicad_sym", symbol_lib(symbol("A"), symbol("C")))
        self.publish(one, "Lib/a.kicad_sym")
        self.assertEqual([e["work_matches_source"] for e in explained(two)], [False])
        self.lib.write_bytes(first)
        self.assertEqual(explained(two), [])
        code, _, err = kai("start", self.src / "Two", "--new", "--successor-of", two.path.name, "--reason", "r")
        self.assertEqual(code, 2)
        self.assertIn("without a validated publication record", err)

    def test_a_publication_older_than_the_run_explains_no_later_drift(self):
        one, _, _ = self.published()
        published = self.lib.read_bytes()
        self.lib.write_text(symbol_lib(symbol("Owner")), encoding="utf-8")
        three = self.project_run("Three")
        three.meta["created"] = "9999-01-01T00:00:00"
        three.save()
        self.lib.write_bytes(published)
        out = kai("verify-source", three.path)[1]
        self.assertEqual((out["unapproved_source_changes"], out["explained_external_applies"]), ([str(self.lib)], []))

    def test_a_successor_starts_from_the_current_source_and_inherits_nothing(self):
        one, two, record = self.published()
        (two.tree() / "Two/note.txt").write_text("unpublished")
        two.meta["gate"] = {"status": "PASS", "reason": "old"}
        two.meta["accepted"] = [{"candidate": "x"}]
        two.save()
        before = tree_state(two.path)
        code, ctx, err = kai("start", self.src / "Two", "--new", "--name", "Two", "--successor-of", two.path.name,
                             "--reason", "library published")
        self.assertEqual(code, 0, err)
        self.assertEqual(tree_state(two.path), before)
        run = Run(Path(ctx["run"]))
        link = run.meta["predecessor"]
        self.assertEqual(ctx["predecessor"], link)
        self.assertEqual((link["run"], link["reason"], link["unpublished_work"]),
                         (two.path.name, "library published", ["Two/note.txt"]))
        self.assertEqual([(c["path"], c["run"], c["record"]) for c in link["shared_changes"]],
                         [(str(self.lib), one.path.name, record["record"])])
        self.assertEqual(link["run_json_sha256"], core.sha256_file(two.meta_path))
        self.assertEqual((run.meta["gate"]["status"], run.meta["accepted"]), ("UNSET", []))
        self.assertFalse((run.tree() / "Two/note.txt").exists())
        self.assertTrue(any("note.txt" in n for n in ctx["notes"]))
        self.assertEqual(kai("verify-source", run.path)[0], 0)
        listed = {r["name"]: r.get("predecessor") for r in kai("list")[1]["runs"]}
        self.assertEqual(listed[run.path.name], two.path.name)

    def test_only_the_conflicting_unit_and_unexplained_changes_are_refused(self):
        one, two = self.project_run("One"), self.project_run("Two")
        three = self.project_run("Three")
        self.edit(two, "Lib/a.kicad_sym", symbol_lib(symbol("Mine")))
        self.edit(one, "Lib/a.kicad_sym", self.NEW)
        self.publish(one, "Lib/a.kicad_sym")

        def successor(name, old, *options):
            return kai("start", self.src / name, "--new", "--successor-of", old, "--reason", "r", *options)
        count = len(list(self.runs.iterdir()))
        code, _, err = successor("Two", two.path.name)
        self.assertEqual(code, 2)
        self.assertIn("unpublished edits of files published since: Lib/a.kicad_sym", err)
        for argv in (("Three", two.path.name), ("Three", "missing"), ("Three", "..")):
            self.assertEqual(successor(*argv)[0], 2, argv)
        self.assertEqual(kai("start", self.src / "Three", "--successor-of", three.path.name)[0], 2)
        self.assertEqual(kai("start", self.src / "Three", "--new", "--reason", "r")[0], 2)
        with lifecycle.run_lock(three.path, "kai route"), mock.patch.object(lifecycle, "_held", {}):
            self.assertIn("unstable", successor("Three", three.path.name)[2])
        self.assertEqual(len(list(self.runs.iterdir())), count)
        self.assertEqual(successor("Three", three.path.name)[0], 0)
        (self.src / "Three/Three.kicad_sch").write_text("(kicad_sch by hand)")
        code, _, err = successor("Three", three.path.name)
        self.assertEqual(code, 2)
        self.assertIn("without a validated publication record", err)

    def test_a_closed_run_explains_nothing_but_is_shown(self):
        one, two, _ = self.published()
        self.assertEqual(kai("close", one.path, "--status", "done")[0], 0)
        out = kai("verify-source", two.path)[1]
        self.assertEqual((out["source_acceptable"], out["explained_external_applies"]), (False, []))
        self.assertEqual([(a["path"], a["run"]) for a in out["archived_unverified_applies"]],
                         [(str(self.lib), one.path.name)])

    def test_a_start_job_carries_the_successor_link_through_its_reservation(self):
        _, two, _ = self.published()
        request = {"schema": "kai.job-request/1", "request_id": "c" * 32, "operation": "run.start",
                   "parameters": {"source": str(self.src / "Two/Two.kicad_pro"), "new": True, "name": "two",
                                  "successor_of": two.path.name, "reason": "library published"}}
        for change in ({"new": False}, {"reason": None}, {"successor_of": None}):
            p = {k: v for k, v in {**request["parameters"], **change}.items() if v is not None}
            with self.assertRaises(ValueError):
                job_schema.validate_request({**request, "parameters": p})
        with mock.patch.object(core, "DATA_ROOT", self.root), mock.patch.object(core, "RUNS", self.runs):
            args = job_schema.start_namespace(job_schema.validate_request(request))
            reservation = lifecycle.reserve_start(args, request["request_id"])
            with self.assertRaisesRegex(ValueError, "does not match reservation"):
                lifecycle.start_into_reservation(Namespace(**{**vars(args), "reason": "other"}), reservation)
            with mock.patch.object(sys, "stdout", mock.MagicMock()):
                self.assertEqual(lifecycle.start_into_reservation(args, reservation), 0)
        meta = json.loads((self.runs / f"start-{'c' * 32}" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["predecessor"]["run"], two.path.name)
