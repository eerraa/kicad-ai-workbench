"""Synthetic, isolated review packet and provenance tests."""
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
from unittest.mock import patch

from test_lifecycle import Base, Capture, kai
from kai import core, export, review_plan, schematic
from kai.run import Run


class ReviewPlanTest(Base):
    def setUp(self):
        super().setUp()
        self.root = self.new_run()
        self.record = Run(self.root)
        self.record.meta["profile"] = {"context_skip_refs": "^C"}
        self.record.save()
        self.pdf = self.root / "work/p/datasheets/device.rev1.pdf"
        core.write_bytes(self.pdf, b"original synthetic document")
        self.board = self.root / "work/p/p.kicad_pcb"
        core.write_text(self.board, '(kicad_pcb (footprint "C" (path "/sheet/c") (uuid "fp") '
                                  '(pad "1" smd rect (net 1 "VCC") (uuid "pad"))))')
        self.comps = [{"ref": "C1", "kiid_paths": ["/sheet/c"]}, {"ref": "U1", "kiid_paths": ["/u"]}]
        core.write_json(self.root / "analysis/manifest.json", {"current": "analysis-1"})
        core.write_json(self.root / "analysis/analysis-1/schematic.json",
                        {"components": [{"reference": c["ref"]} for c in self.comps]})
        core.write_json(self.root / "analysis/analysis-1/pcb.json", {})
        core.write_json(self.root / "reports/erc-work.json", {})
        self.netlist = self.root / "reports/netlist-work.parsed.json"
        core.write_json(self.netlist, {"components": self.comps,
                                      "nets": [{"name": "VCC", "nodes": [{"ref": "C1", "pin": "1"}]}]})
        self.script = self.root / "analysis/helpers/test.py"
        core.write_text(self.script, "# version 1")
        with patch.object(schematic, "run_cmd", return_value=(0, "{}", "", 0)):
            self.assertEqual(kai("happy", self.root)[0], 0)

    def test_stale_static_analysis_cannot_seed_new_review(self):
        core.write_json(self.root / "analysis/analysis-1/schematic.json", {"changed": True})
        with self.assertRaisesRegex(ValueError, "kai happy"):
            self.plan()

    def test_pcb_path_can_include_only_the_actual_root_sheet_uuid(self):
        sheet = self.record.project_files()["sch"]
        core.write_text(sheet, '(kicad_sch (uuid "root"))')
        fp = '(footprint "C" (path "{path}") (uuid "fp") (pad "1" smd rect (net 1 "VCC") (uuid "pad")))'
        spec = [{"ref": "C1", "pin": "1", "basis": "pcb", "requirement": "supply",
                 "source": "spec", "groups": ["power"]}]
        for paths, resolved in [(["/root/sheet/c"], True), (["/foreign/sheet/c"], False),
                                (["/sheet/c", "/root/sheet/c"], False)]:
            with self.subTest(paths=paths):
                core.write_text(self.board, "(kicad_pcb " + "".join(fp.format(path=p) for p in paths) + ")")
                items, _ = review_plan._inventory(self.record, spec)
                item = next(it for it in items.values() if it["ref"] == "C1")
                self.assertEqual(item["resolved"], resolved)

    def plan(self, items=None):
        spec = None
        if items is not None:
            spec = "review/scope.json"
            core.write_json(self.root / spec, {"items": items})
        with patch.object(schematic, "run_erc"), patch.object(schematic, "run_netlist"):
            self.info = review_plan._create(self.record, spec)
        self.plan_id = self.info["plan_id"]
        self.data = core.read_json(self.root / self.info["path"])
        self.packet = self.root / self.info["packet"]
        self.out = self.root / self.info["submissions"]

    def submit(self, group="schematic"):
        doc = core.read_json(self.packet / "templates" / f"{group}.json")
        for row in doc["results"]:
            item = self.data["items"][row["item_id"]]
            ref = item["ref"]
            evidence = {"components": [ref], "computation": {"description": "1+1", "result": "2",
                                                              "script": "analysis/helpers/test.py"}}
            if "pin" in item:
                evidence["pins"] = [ref + "." + item["pin"]]
            finding = {"severity": "info", "category": "power", "confidence": "high",
                       "summary": "verified " + ref, "evidence": evidence}
            row.update(outcome="confirmed", reason="computed", findings=[finding])
        core.write_json(self.out / f"{group}.json", doc)
        return doc

    def merge(self, *, partial=False, change=None):
        def fake_gate(args, **kw):
            path = Path(args[2])
            doc = core.read_json(path)
            for i, f in enumerate(doc["findings"]):
                f.update(finding_id=f"DR-{i}", evidence_checked="partial" if partial else "full")
            core.write_json(path, doc)
            if change:
                change()
            n = len(doc["findings"])
            return 0, f"deep_review gate: {n} verified ({n if partial else 0} partial), 0 quarantined", "", 0
        with patch.object(schematic, "run_cmd", side_effect=fake_gate), redirect_stdout(Capture()):
            self.assertEqual(schematic.cmd_review_merge(Namespace(run=self.root, plan_id=self.plan_id)), 0)
        return core.read_json(self.root / "reports/deep-review-summary.json")

    def refused(self, text, ident="active"):
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            review_plan.for_merge(self.record, self.plan_id if ident == "active" else ident)
        self.assertIn(text, err.getvalue())

    def test_all_components_even_hidden_and_packet_has_no_shared_writable_links(self):
        self.plan()
        self.assertEqual({x["ref"] for x in self.data["items"].values()}, {"C1", "U1"})
        copy = self.packet / "inputs" / self.pdf.relative_to(self.root)
        self.assertFalse(os.path.samefile(copy, self.pdf))
        self.assertEqual(core.sha256_file(copy), core.sha256_file(self.pdf))
        self.assertEqual(review_plan.status(self.record)["state"], "pending")
        self.refused("missing")
        self.submit()
        core.write_bytes(copy, b"changed")
        self.refused("packet input changed")

    def test_missing_empty_duplicate_foreign_and_unexpected(self):
        self.plan()
        self.refused("plan-id", None)
        self.refused("plan-id", "../outside")
        for issue, update in [
            ("empty", lambda d: d.update(results=[])),
            ("foreign", lambda d: d.update(plan_id="0" * 32)),
            ("foreign", lambda d: d.update(input_sha256="old")),
            ("duplicate", lambda d: d["results"].append(d["results"][0])),
            ("missing items", lambda d: d["results"].pop()),
            ("evidence required", lambda d: d["results"][0].update(findings=[])),
            ("wrong target", lambda d: d["results"][0]["findings"][0]["evidence"].update(components=["R9"])),
            ("invalid run-relative", lambda d: d["results"][0]["findings"][0]["evidence"]["computation"].update(
                script="../other.py")),
        ]:
            with self.subTest(issue=issue):
                doc = self.submit()
                update(doc)
                core.write_json(self.out / "schematic.json", doc)
                self.refused(issue)
        self.submit()
        core.write_json(self.out / "old.json", {})
        self.refused("unexpected")

    def test_structured_citations_must_exist_in_the_bound_netlist(self):
        self.plan()
        for field, value in [("nets", ["VCC", "MID"]), ("pins", ["C1.99"]),
                             ("components", ["C1", "U1", "OTHER"]), ("components", "C1 U1")]:
            with self.subTest(field=field, value=value):
                doc = self.submit()
                doc["results"][0]["findings"][0]["evidence"][field] = value
                core.write_json(self.out / "schematic.json", doc)
                self.refused("netlist")

    def test_identity_and_conflicts_are_per_requirement_plus_target(self):
        self.plan([{"ref": "C1", "requirement": "value", "source": "spec", "groups": ["a", "b"]},
                   {"ref": "C1", "pin": "1", "basis": "pcb", "requirement": "return path",
                    "source": "spec", "groups": ["a"]}])
        self.submit()
        self.submit("b")
        a = self.submit("a")
        rows = a["results"]
        self.assertNotEqual(rows[0]["item_id"], rows[1]["item_id"])
        link = self.data["items"][rows[1]["item_id"]]
        self.assertTrue(link["resolved"])
        self.assertEqual(link["target"]["footprints"][0]["pads"][0]["uuid"], "pad")
        rows[1].update(outcome="unverifiable", findings=[])
        core.write_json(self.out / "a.json", a)
        summary = self.merge()
        self.assertTrue(summary["review_plan"]["incomplete"])
        self.assertEqual(review_plan.status(self.record)["state"], "incomplete")
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            review_plan.require_complete(self.record, summary)
        rows[0].update(outcome="unverifiable", findings=[])
        core.write_json(self.out / "a.json", a)
        self.refused("conflicting")

    def test_partial_or_stale_evidence_does_not_qualify(self):
        self.plan()
        self.submit()
        self.merge(partial=True)
        self.assertEqual(review_plan.status(self.record)["state"], "incomplete")
        self.merge()
        self.assertTrue(review_plan.status(self.record)["complete"])
        core.write_text(self.script, "# changed")
        self.assertEqual(review_plan.status(self.record)["state"], "stale")

    def test_plan_does_not_reuse_legacy_groups_and_survives_scratch_cleanup(self):
        self.plan()
        self.submit()
        core.write_json(self.root / "analysis/deep_review.parts/old.json", [{"summary": "old"}])
        self.assertEqual(review_plan.status(self.record)["state"], "ready")
        summary = self.merge()
        self.assertEqual(summary["groups"], {"schematic": 2})
        core.remove_tree(self.packet, self.root)
        review_plan.require_complete(self.record, summary)
        self.record.meta["gate"] = {"status": "PASS", "bound": export.gate_binding(self.record)}
        self.assertTrue(export.gate_integrity(self.record)["valid"])
        core.write_text(self.board, "(kicad_pcb)")
        self.assertTrue(export.gate_integrity(self.record)["valid"])
        core.write_bytes(self.pdf, b"replaced")
        self.assertEqual(export.gate_integrity(self.record)["status"], "INVALIDATED")

    def test_review_inputs_rechecked_before_publication(self):
        self.plan()
        self.submit()
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.merge(change=lambda: core.write_bytes(self.pdf, b"new"))
        self.assertFalse((self.root / "analysis/deep_review.json").exists())
        self.assertEqual(review_plan.status(self.record)["state"], "stale")

    def test_scope_saved_during_checks_cannot_bind_the_old_requirements_to_new_bytes(self):
        spec = "review/scope.json"
        item = {"ref": "C1", "requirement": "supply", "source": "spec", "groups": ["power"]}
        core.write_json(self.root / spec, {"items": [item]})

        def save(*args, **kwargs):
            core.write_json(self.root / spec, {"items": [dict(item, requirement="changed")]})

        with patch.object(schematic, "run_erc", side_effect=save), patch.object(schematic, "run_netlist"):
            with self.assertRaisesRegex(ValueError, "scope changed"):
                review_plan._create(self.record, spec)
        self.assertNotIn("review_plan", Run(self.root).meta)

    def test_concurrent_submission_save_cannot_bind_new_digest_to_old_findings(self):
        self.plan()
        doc = self.submit()
        target = self.out / "schematic.json"
        read_bytes = Path.read_bytes
        saved = False

        def read_and_save(path):
            nonlocal saved
            raw = read_bytes(path)
            if path == target and not saved:
                saved = True
                doc["results"][0]["findings"][0]["summary"] = "revised after first read"
                core.write_json(target, doc)
            return raw

        with patch.object(Path, "read_bytes", read_and_save), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.merge()
        self.assertTrue(saved)
        self.assertFalse((self.root / "analysis/deep_review.json").exists())

    def test_cli_with_installed_gate_and_missing_submission_after_pass(self):
        if not (core.HAPPY / "skills/kicad/review/scripts/deep_review_gate.py").is_file():
            self.skipTest("kicad-happy review gate is not installed")
        with patch.object(schematic, "run_erc"), patch.object(schematic, "run_netlist"):
            rc, self.info, err = kai("review", "plan", self.root)
        self.assertEqual(rc, 0, err)
        self.packet = self.root / self.info["packet"]
        self.out = self.root / self.info["submissions"]
        self.data = core.read_json(self.root / self.info["path"])
        self.submit()
        rc, summary, err = kai("review-merge", self.root, "--plan-id", self.info["plan_id"])
        self.assertEqual(rc, 0, (err, summary))
        self.assertEqual(summary["verified"], 2, summary)
        self.assertEqual(kai("gate", self.root, "--status", "PASS", "--reason", "test")[0], 0)
        core.write_json(self.root / "reports/erc-work.json", {"seconds": 7.4})
        self.assertTrue(export.gate_integrity(Run(self.root))["valid"])
        (self.out / "schematic.json").unlink()
        self.assertFalse(export.gate_integrity(Run(self.root))["valid"])
        self.assertEqual(kai("gate", self.root, "--status", "PASS", "--reason", "test")[0], 2)

    def test_stable_identity_across_pdf_change_not_other_sheet(self):
        self.plan()
        original = set(self.data["items"])
        digest = self.info["input_sha256"]
        core.write_bytes(self.pdf, b"another")
        self.plan()
        self.assertEqual(original, set(self.data["items"]))
        self.assertNotEqual(self.info["input_sha256"], digest)
        doc = core.read_json(self.netlist)
        doc["components"][0]["kiid_paths"] = ["/second/c"]
        core.write_json(self.netlist, doc)
        self.plan()
        self.assertEqual(len(original - set(self.data["items"])), 1)

    def complete_plan(self, *, pcb=False, partial=False):
        self.plan([{"ref": "C1", "pin": "1", "basis": "pcb" if pcb else "schematic",
                    "requirement": "supply", "source": "spec", "groups": ["power"]}])
        doc = self.submit("power")
        evidence = doc["results"][0]["findings"][0]["evidence"]
        evidence.pop("computation")
        evidence["datasheet"] = [{"mpn": "device.rev1.pdf", "page": 1, "quote": "synthetic"}]
        core.write_json(self.out / "power.json", doc)
        self.submit()
        self.merge(partial=partial)

    def reuse(self, *flags):
        with patch.object(schematic, "run_erc"), patch.object(schematic, "run_netlist"):
            return kai("review", "plan", self.root, "--reuse-from", self.plan_id, *flags)

    def test_reuse_after_pdf_change_keeps_other_group_and_requires_new_merge(self):
        self.complete_plan()
        old = self.out / "schematic.json"
        digest = core.sha256_file(old)
        core.remove_tree(self.packet, self.root)
        core.write_bytes(self.pdf, b"replaced")
        with patch("kai.guidance._checks", return_value=[]):
            rc, status, err = kai("status", self.root, "--next")
            self.assertEqual(rc, 0, err)
            self.assertIn(f"--reuse-from {self.plan_id}", status["hint"]["command"])
            self.assertFalse(status["approval_required"])
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(info["reused_groups"], ["schematic"])
        self.assertEqual(info["pending_groups"], ["power"])
        self.assertIn("device.rev1.pdf", str(info["recheck_reasons"]["power"]))
        copied = self.root / info["submissions"] / "schematic.json"
        self.assertFalse(os.path.samefile(copied, old))
        self.assertEqual(core.sha256_file(old), digest)
        self.assertEqual(core.read_json(copied)["plan_id"], info["plan_id"])
        self.assertEqual(core.read_json(copied)["input_sha256"], info["input_sha256"])
        self.assertFalse((copied.parent / "power.json").exists())
        self.record = Run(self.root)
        self.assertEqual(review_plan.status(self.record)["state"], "pending")
        self.assertEqual(review_plan.status(self.record)["reused_groups"], ["schematic"])
        self.plan_id, self.out = info["plan_id"], copied.parent
        self.data = core.read_json(self.root / info["path"])
        self.packet = self.root / info["packet"]
        self.refused("missing")
        self.submit("power")
        self.assertFalse(review_plan.status(self.record)["complete"])
        self.assertEqual(self.merge()["verified"], 2)
        self.assertTrue(review_plan.status(self.record)["complete"])
        self.assertFalse(export.gate_integrity(self.record)["valid"])

    def test_reuse_invalidates_only_the_group_using_changed_script(self):
        self.complete_plan()
        core.write_text(self.script, "# changed")
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(info["pending_groups"], ["schematic"])
        self.assertEqual(info["reused_groups"], ["power"])

    def test_equivalent_analysis_refresh_preserves_review_and_gate_but_not_changed_output(self):
        self.complete_plan()
        self.record.meta["gate"] = {"status": "PASS", "bound": export.gate_binding(self.record)}
        self.record.save()
        self.assertTrue(export.gate_integrity(self.record)["valid"])
        old = self.root / "analysis/analysis-1/schematic.json"
        for current in ("analysis-1", "analysis-2"):
            core.write_json(self.root / "analysis/manifest.json", {"current": current, "generated": "later"})
            dst = self.root / "analysis" / current / "schematic.json"
            if dst != old:
                core.write_bytes(dst, old.read_bytes())
                core.write_text(self.board, "(kicad_pcb)")
            with patch.object(schematic, "run_cmd", return_value=(0, "{}", "", 0)):
                self.assertEqual(kai("happy", self.root, "--no-pcb")[0], 0)
            self.assertTrue(export.gate_integrity(self.record)["valid"])
            review_plan.for_merge(self.record, self.plan_id)
        core.write_json(dst, {"different": True})
        with patch.object(schematic, "run_cmd", return_value=(0, "{}", "", 0)):
            self.assertEqual(kai("happy", self.root, "--no-pcb")[0], 0)
        self.assertFalse(export.gate_integrity(self.record)["valid"])
        self.refused("stale")

    def test_new_analysis_must_be_verified_even_when_its_bytes_match(self):
        self.complete_plan()
        core.write_json(self.root / "analysis/manifest.json", {"current": "unverified"})
        core.write_bytes(self.root / "analysis/unverified/schematic.json",
                         (self.root / "analysis/analysis-1/schematic.json").read_bytes())
        self.assertEqual(review_plan.status(self.record)["state"], "stale")
        self.refused("stale")

    def test_repeated_reuse_after_script_change_keeps_plan_id_and_recheck_guidance(self):
        self.complete_plan()
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.plan_id = info["plan_id"]
        self.record = Run(self.root)
        self.merge()
        core.write_text(self.script, "# revised")
        self.assert_script_recheck()

    def test_missing_script_after_merge_is_stale_with_recheck_guidance(self):
        self.complete_plan()
        self.script.unlink()
        self.assert_script_recheck()

    def assert_script_recheck(self):
        with patch("kai.guidance._checks", return_value=[]):
            rc, nxt, err = kai("status", self.root, "--next")
        self.assertEqual(rc, 0, err)
        self.assertEqual(nxt["review_plan"]["state"], "stale")
        self.assertFalse(nxt["review_plan"]["complete"])
        self.assertIn(f"--reuse-from {self.plan_id}", nxt["hint"]["command"])
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(info["pending_groups"], ["schematic"])
        self.assertEqual(info["reused_groups"], ["power"])

    def test_corrected_partial_merge_suggests_same_plan_merge_without_granting_pass(self):
        self.complete_plan(partial=True)
        self.assertEqual(review_plan.status(self.record)["state"], "incomplete")
        path = self.out / "power.json"
        doc = core.read_json(path)
        doc["results"][0]["findings"][0]["evidence"]["datasheet"][0]["quote"] = "corrected"
        core.write_json(path, doc)
        with patch("kai.guidance._checks", return_value=[]):
            rc, nxt, err = kai("status", self.root, "--next")
        self.assertEqual(rc, 0, err)
        self.assertEqual(nxt["review_plan"]["state"], "ready")
        self.assertFalse(nxt["review_plan"]["complete"])
        self.assertIn(f"--plan-id {self.plan_id}", nxt["hint"]["command"])
        self.merge()
        self.assertTrue(review_plan.status(self.record)["complete"])

    def test_reuse_refuses_partial_merge_or_untrusted_summary(self):
        self.complete_plan(partial=True)
        self.assertEqual(self.reuse()[0], 2)
        summary = self.merge()
        summary["verified"] = 42
        core.write_json(self.root / "reports/deep-review-summary.json", summary)
        self.assertEqual(self.reuse()[0], 2)
        self.assertEqual(Run(self.root).meta["review_plan"]["plan_id"], self.plan_id)

    def test_reused_results_and_scripts_cannot_change_before_merge(self):
        self.complete_plan()
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(info["pending_groups"], [])
        self.assertFalse(review_plan.status(Run(self.root))["complete"])
        self.record = Run(self.root)
        self.plan_id = info["plan_id"]
        core.write_text(self.script, "# changed")
        self.refused("reused")
        core.write_text(self.script, "# version 1")
        path = self.root / info["submissions"] / "schematic.json"
        doc = core.read_json(path)
        doc["results"][0]["reason"] = "different"
        core.write_json(path, doc)
        self.refused("reused")

    def test_reuse_can_force_group_and_invalidate_edited_source(self):
        self.complete_plan()
        self.assertEqual(self.reuse("--recheck", "unknown")[0], 2)
        self.assertEqual(self.reuse("--reuse-from", "../invalid")[0], 2)
        path = self.out / "power.json"
        core.write_json(path, {})
        rc, info, err = self.reuse("--recheck", "schematic")
        self.assertEqual(rc, 0, err)
        self.assertFalse(info["reused_groups"])
        self.assertEqual(info["pending_groups"], ["power", "schematic"])

    def test_reuse_pcb_change_does_not_invalidate_schematic_only_group(self):
        self.complete_plan(pcb=True)
        core.write_text(self.board, self.board.read_text() + "\n")
        with patch.object(schematic, "run_cmd", return_value=(0, "{}", "", 0)):
            self.assertEqual(kai("happy", self.root)[0], 0)
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(info["reused_groups"], ["schematic"])
        self.assertEqual(info["pending_groups"], ["power"])
        self.assertIn("work/p/p.kicad_pcb", info["recheck_reasons"]["power"])

    def test_reuse_falls_back_when_shared_input_changed(self):
        self.complete_plan()
        core.write_json(self.root / "reports/erc-work.json", {"changed": True})
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.assertFalse(info["reused_groups"])
        self.assertEqual(info["pending_groups"], ["power", "schematic"])
        self.assertIn("reports/erc-work.json", info["recheck_reasons"]["schematic"])

    def test_changed_sheet_invalidates_its_groups_and_connected_components(self):
        root = self.record.project_files()["sch"]
        sheet = root.parent / "child.kicad_sch"
        core.write_text(root, '(kicad_sch (sheet (property "Sheetfile" "child.kicad_sch")))')
        core.write_text(sheet, '(kicad_sch)')
        nl = core.read_json(self.netlist)
        nl["sheets"] = [{"source": root.name, "tstamps": "/"}, {"source": sheet.name, "tstamps": "/sheet/"}]
        nl["components"][0]["sheetpath"] = {"tstamps": "/sheet/"}
        nl["components"][1]["sheetpath"] = {"tstamps": "/"}
        core.write_json(self.netlist, nl)
        with patch.object(schematic, "run_cmd", return_value=(0, "{}", "", 0)):
            self.assertEqual(kai("happy", self.root)[0], 0)
        self.complete_plan()
        core.write_text(sheet, '(kicad_sch (text "annotated"))')
        with patch.object(schematic, "run_cmd", return_value=(0, "{}", "", 0)):
            self.assertEqual(kai("happy", self.root)[0], 0)
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(info["reused_groups"], ["schematic"])
        self.assertEqual(info["pending_groups"], ["power"])
        from kai.review_reuse import _affected_refs
        nl["nets"][0]["nodes"].append({"ref": "U1", "pin": "2"})
        self.assertEqual(_affected_refs(nl, {sheet.name}, {root.name, sheet.name}), {"C1", "U1"})
        self.assertIsNone(_affected_refs(nl, {sheet.name}, {root.name, sheet.name, "other/" + sheet.name}))

    def test_same_plan_id_with_changed_review_engine_requires_fresh_review(self):
        self.complete_plan()
        with patch("kai.review_reuse.engine_digest", return_value="new"):
            self.assertEqual(self.reuse()[0], 2)
        self.assertEqual(Run(self.root).meta["review_plan"]["plan_id"], self.plan_id)

    def test_same_scope_different_requirement_source(self):
        self.complete_plan()
        spec = self.root / "review/scope.json"
        rows = core.read_json(spec)
        rows["items"][0]["source"] = "rev2"
        core.write_json(spec, rows)
        rc, info, err = self.reuse()
        self.assertEqual(rc, 0, err)
        self.assertEqual(info["reused_groups"], ["schematic"])
        self.assertEqual(info["pending_groups"], ["power"])

    def test_reuse_cannot_drop_an_existing_required_review(self):
        self.complete_plan()
        spec = self.root / "review/scope.json"
        rows = core.read_json(spec)
        rows["items"][0]["required"] = False
        core.write_json(spec, rows)
        rc, _, err = self.reuse()
        self.assertEqual(rc, 2, err)
        self.assertIn("required", err)
        self.assertEqual(Run(self.root).meta["review_plan"]["plan_id"], self.plan_id)

    def test_missing_plan_hash_never_bypasses_integrity_check(self):
        self.complete_plan()
        self.record.meta["review_plan"]["sha256"] = None
        self.refused("review file changed")
