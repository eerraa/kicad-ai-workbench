"""Regression tests for public-release hardening: VERIFIED integrity, datasheet SSRF, --plan, and platform gate."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import core, export as exportmod, lifecycle, project, report, schematic, source_apply  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.run import Run  # noqa: E402
from test_lifecycle import kai  # noqa: E402


class GateEvidenceAndFindingIdTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.runs = self.root / "runs"
        for patch in (
            mock.patch.object(runmod, "RUNS", self.runs),
            mock.patch.object(project, "RUNS", self.runs),
            mock.patch.object(lifecycle, "RUNS", self.runs),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, None)
        self.run_dir = self.runs / "r1"
        (self.run_dir / "work" / "p").mkdir(parents=True)
        (self.run_dir / "original" / "p").mkdir(parents=True)
        (self.run_dir / "work" / "p" / "p.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")
        (self.run_dir / "work" / "p" / "p.kicad_pro").write_text("{}", encoding="utf-8")
        core.write_json(self.run_dir / "run.json", {
            "kind": "project", "name": "r1", "copied_dirs": ["p"],
            "project_rel_dir": "p", "project_name": "p",
            "source_root": str(self.root / "src"), "source_project": str(self.root / "src" / "p" / "p.kicad_pro"),
            "profile": {"_chain": ["default"], "design_policy": "provisional"},
        })

    def _seed_evidence(self, findings=(), summary_extra=None):
        core.write_json(self.run_dir / "reports" / "erc-work.json", {"by_severity": {}})
        core.write_json(self.run_dir / "analysis" / "deep_review.json", {
            "findings": list(findings), "quarantined": [],
        })
        core.write_json(self.run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(self.run_dir)),
            "verified": len(findings), "quarantined": [], **(summary_extra or {}),
        })

    def test_gate_pass_refuses_missing_evidence_and_allows_conditional(self):
        rc, _, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "no evidence")
        self.assertEqual(rc, 2)
        self.assertIn("reports/erc-work.json", err)
        self.assertIn("analysis/deep_review.json", err)
        # CONDITIONAL / BLOCKED do not require full evidence files.
        rc_c, out_c, err_c = kai("gate", self.run_dir, "--status", "CONDITIONAL", "--reason", "partial")
        self.assertEqual(rc_c, 0, err_c)
        self.assertEqual(out_c["status"], "CONDITIONAL")

    def test_gate_pass_requires_finding_id_in_reason_for_confirmed_errors(self):
        self._seed_evidence(findings=[
            {"finding_id": "DR-001", "severity": "error", "summary": "Overvoltage risk"},
            {"finding_id": "DR-002", "severity": "warning", "summary": "Margin note"},
        ])
        rc, _, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "looks fine")
        self.assertEqual(rc, 2)
        self.assertIn("DR-001", err)
        rc2, out2, err2 = kai("gate", self.run_dir, "--status", "PASS",
                              "--reason", "Accepted DR-001 per external bench test")
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(out2["status"], "PASS")
        self.assertEqual(exportmod.gate_integrity(Run(self.run_dir))["status"], "PASS")

    def test_gate_pass_refuses_errored_deep_review_summary(self):
        self._seed_evidence(summary_extra={"error": "evidence gate failed"})
        rc, _, err = kai("gate", self.run_dir, "--status", "PASS", "--reason", "ok")
        self.assertEqual(rc, 2)
        self.assertIn("evidence gate failed", err)

    def test_gate_pass_refuses_stale_review_after_schematic_edit_and_handcrafted_summary(self):
        # 1. Hand-written summary without review-merge provenance is refused.
        core.write_json(self.run_dir / "reports" / "erc-work.json", {"by_severity": {}})
        core.write_json(self.run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        core.write_json(self.run_dir / "reports" / "deep-review-summary.json", {"verified": 0, "quarantined": []})
        rc_hand, _, err_hand = kai("gate", self.run_dir, "--status", "PASS", "--reason", "handcrafted")
        self.assertEqual(rc_hand, 2)
        self.assertIn("provenance", err_hand)

        # 2. Properly bound review-merge summary becomes stale if the schematic changes before gate PASS.
        self._seed_evidence()
        (self.run_dir / "work" / "p" / "p.kicad_sch").write_text("(kicad_sch (version 20250114))\n", encoding="utf-8")
        rc_stale, _, err_stale = kai("gate", self.run_dir, "--status", "PASS", "--reason", "reusing old review")
        self.assertEqual(rc_stale, 2)
        self.assertIn("schematic sheets changed after review-merge", err_stale)

        # 3. Tampering with deep_review.json after review-merge is also refused.
        self._seed_evidence()
        core.write_json(self.run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": [], "tampered": True})
        rc_tamp, _, err_tamp = kai("gate", self.run_dir, "--status", "PASS", "--reason", "tampered")
        self.assertEqual(rc_tamp, 2)
        self.assertIn("analysis/deep_review.json changed after review-merge", err_tamp)

    def test_legacy_unbound_pass_is_never_verified(self):
        run = Run(self.run_dir)
        run.meta["gate"] = {"status": "PASS", "reason": "legacy", "at": core.now()}
        run.save()
        wf = exportmod.work_files(run)
        core.write_json(run.reports / "final.json", {
            "at": core.now(), "work_files": wf, "verdict": {"status": "PASS", "reasons": [], "notes": []},
        })
        run.journal("final", gate="LEGACY_UNBOUND", verdict="PASS")
        st = exportmod.release_status(Run(self.run_dir), wf)
        self.assertEqual(st["release_status"], exportmod.UNVERIFIED)
        self.assertEqual(st["gate"]["status"], exportmod.LEGACY_UNBOUND)
        self.assertIn("verified_scope", st)
        self.assertTrue(any("LEGACY_UNBOUND" in r for r in st["release_reasons"]), st["release_reasons"])


class DatasheetDownloaderHardeningTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dest = Path(t.name) / "part.pdf"

    def test_rejects_non_https_and_credentials_and_local_hosts(self):
        for bad in (
            "http://example.com/ds.pdf",
            "file:///C:/Windows/win.ini",
            "https://user:pass@example.com/ds.pdf",
            "https://localhost/ds.pdf",
            "https://printer.local/ds.pdf",
            "https://127.0.0.1/ds.pdf",
            "https://10.0.0.5/ds.pdf",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/ds.pdf",
        ):
            with self.subTest(url=bad):
                res = schematic._fetch_pdf(bad, self.dest)
                self.assertFalse(res["ok"], (bad, res))
                self.assertFalse(self.dest.exists())

    def test_rejects_dns_resolving_to_private_or_loopback_ip(self):
        for ip in ("127.0.0.1", "192.168.1.10", "172.16.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"):
            with self.subTest(ip=ip):
                fake_dns = lambda host, port, type=0, _ip=ip: [(2, 1, 0, "", (_ip, 443))]
                res = schematic._fetch_pdf("https://datasheets.example.com/p.pdf", self.dest, resolver=fake_dns)
                self.assertFalse(res["ok"])
                self.assertIn("non-public", res["error"])
                self.assertFalse(self.dest.exists())

    def test_rejects_redirect_to_private_ip_oversized_and_non_pdf_and_uses_honest_ua(self):
        public_dns = lambda host, port, type=0: [(2, 1, 0, "", ("93.184.216.34", 443))]
        captured = {}

        def make_opener(chunks, final_url="https://datasheets.example.com/p.pdf"):
            resp = mock.MagicMock()
            resp.__enter__.return_value.read.side_effect = [*chunks, b""]
            resp.__enter__.return_value.geturl.return_value = final_url
            opener = mock.MagicMock()

            def _open(req, timeout=None):
                captured["ua"] = req.get_header("User-agent")
                return resp

            opener.open.side_effect = _open
            return opener

        # Non-PDF response rejected
        with mock.patch("urllib.request.build_opener", return_value=make_opener([b"<html>not a pdf</html>"])):
            res = schematic._fetch_pdf("https://datasheets.example.com/p.pdf", self.dest, resolver=public_dns)
        self.assertFalse(res["ok"])
        self.assertIn("not a PDF", res["error"])
        self.assertIn("kicad-ai-workbench", captured["ua"])
        self.assertNotIn("Chrome/", captured["ua"])

        # Oversized response rejected
        with mock.patch("urllib.request.build_opener", return_value=make_opener([b"%PDF-1.7", b"x" * 200])):
            res = schematic._fetch_pdf("https://datasheets.example.com/p.pdf", self.dest,
                                       max_bytes=50, resolver=public_dns)
        self.assertFalse(res["ok"])
        self.assertIn("size limit", res["error"])
        self.assertFalse(self.dest.exists())

        # Redirect landing on private IP rejected
        with mock.patch("urllib.request.build_opener",
                        return_value=make_opener([b"%PDF-1.7 ok"], final_url="https://127.0.0.1/secret.pdf")):
            res = schematic._fetch_pdf("https://datasheets.example.com/p.pdf", self.dest, resolver=public_dns)
        self.assertFalse(res["ok"])
        self.assertIn("non-public", res["error"])
        self.assertFalse(self.dest.exists())


class PlanBindingAndPlatformGateTest(unittest.TestCase):
    def test_linux_supported_and_unknown_hosts_always_refused(self):
        with mock.patch.object(core.os, "name", "posix"), mock.patch.object(sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KAI_ALLOW_UNSUPPORTED_PLATFORM", None)
            core.require_supported_platform()
            for override in ({}, {"KAI_ALLOW_UNSUPPORTED_PLATFORM": "1"}):
                err = io.StringIO()
                with mock.patch.dict(os.environ, override), mock.patch.object(sys, "platform", "darwin"), \
                        redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                    core.require_supported_platform()
                self.assertEqual(cm.exception.code, 2)
                self.assertIn("unsupported platform", err.getvalue())

    def test_plan_only_blocks_finalizing_commands_and_source_apply_plan_hash_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "runs"
            src = root / "src" / "p"
            src.mkdir(parents=True)
            (src / "p.kicad_pro").write_text("{}", encoding="utf-8")
            (src / "p.kicad_sch").write_text("(kicad_sch v1)\n", encoding="utf-8")
            run_dir = runs / "r1"
            for tree in ("work", "original"):
                shutil.copytree(src, run_dir / tree / "p")
            core.write_json(run_dir / "run.json", {
                "kind": "project", "name": "r1", "copied_dirs": ["p"], "source_root": str(src.parent),
                "project_rel_dir": "p", "project_name": "p", "source_project": str(src / "p.kicad_pro"),
                "profile": {"_chain": ["default"], "design_policy": "provisional"},
            })
            core.write_json(run_dir / "source-manifest.json", [
                {"rel": f"p/{n}", "source": str(src / n), "sha256": core.sha256_file(src / n)}
                for n in ("p.kicad_pro", "p.kicad_sch")
            ])
            core.write_json(run_dir / "source-listing.json", {
                "dirs": ["p"], "paths": ["p/p.kicad_pro", "p/p.kicad_sch"],
            })
            (run_dir / "work" / "p" / "p.kicad_sch").write_text("(kicad_sch v2)\n", encoding="utf-8")
            snap = {p.relative_to(run_dir / "work").as_posix(): core.sha256_file(p)
                    for p in (run_dir / "work").rglob("*") if p.is_file()}
            core.write_json(run_dir / "reports" / "final.json", {
                "source_apply_work_files": snap, "source_apply_work_stable": True,
                "verdict": {"status": "PASS", "reasons": [], "notes": []},
            })

            with mock.patch.object(runmod, "RUNS", runs), \
                    mock.patch.object(project, "RUNS", runs), \
                    mock.patch.object(lifecycle, "RUNS", runs):
                # Windows supports dry-run and plan binding. Linux must refuse both before taking a lock.
                with mock.patch.dict(os.environ, {"KAI_PLAN_ONLY": "1"}):
                    rc_dry, dry, err_dry = kai("source-apply", run_dir, "p/p.kicad_sch",
                                               "--approval", "reviewed", "--dry-run")
                    if os.name == "nt":
                        self.assertEqual(rc_dry, 0, err_dry)
                        self.assertTrue(dry["dry_run"])
                        self.assertEqual(len(dry["plan_sha256"]), 64)
                    else:
                        self.assertEqual(rc_dry, 2)
                        self.assertIn("requires Windows", err_dry)
                    # Non-dry-run blocked under KAI_PLAN_ONLY=1
                    rc_blk, _, err_blk = kai("source-apply", run_dir, "p/p.kicad_sch",
                                             "--approval", "reviewed", "--plan",
                                             dry["plan_sha256"] if os.name == "nt" else "0" * 64)
                    self.assertEqual(rc_blk, 2)
                    self.assertIn("plan-only" if os.name == "nt" else "requires Windows", err_blk)
                    rc_gate, _, err_gate = kai("gate", run_dir, "--status", "PASS", "--reason", "ok")
                    self.assertEqual(rc_gate, 2)
                    self.assertIn("plan-only", err_gate)
                    rc_opt, _, err_opt = kai("optimize", run_dir, "--nets", "A")
                    self.assertEqual(rc_opt, 2)
                    self.assertIn("plan-only", err_opt)
                    rc_rb, _, err_rb = kai("rollback", run_dir)
                    self.assertEqual(rc_rb, 2)
                    self.assertIn("plan-only", err_rb)
                    rc_bp, _, err_bp = kai("bench-prep", run_dir)
                    self.assertEqual(rc_bp, 2)
                    self.assertIn("plan-only", err_bp)
                    rc_rr, _, err_rr = kai("rules", "refresh", run_dir)
                    self.assertEqual(rc_rr, 2)
                    self.assertIn("plan-only", err_rr)
                    for target in ("skill", "path"):
                        for action in ("install", "uninstall"):
                            with self.subTest(action=action, target=target):
                                rc, _, err = kai("integrate", action, target)
                                self.assertEqual(rc, 2)
                                self.assertIn("requires Windows" if target == "path" and os.name != "nt"
                                              else "plan-only", err)
                    # Read-only integrate status stays allowed in plan-only mode
                    rc_is, _, err_is = kai("integrate", "status")
                    self.assertEqual(rc_is, 0, err_is)

                # Wrong --plan hash is refused without modifying source
                rc_bad, bad, err_bad = kai("source-apply", run_dir, "p/p.kicad_sch",
                                     "--approval", "reviewed", "--plan", "0" * 64)
                if os.name == "nt":
                    self.assertEqual((rc_bad, bad["status"]), (1, "refused"))
                    self.assertIn("--plan hash mismatch", bad["error"])
                else:
                    self.assertEqual(rc_bad, 2)
                    self.assertIn("requires Windows", err_bad)
                self.assertEqual((src / "p.kicad_sch").read_text(encoding="utf-8"), "(kicad_sch v1)\n")

                # Exact --plan hash succeeds on Windows
                if os.name == "nt":
                    rc_ok, ok, err_ok = kai("source-apply", run_dir, "p/p.kicad_sch",
                                            "--approval", "reviewed", "--plan", dry["plan_sha256"])
                    self.assertEqual((rc_ok, ok["status"]), (0, "applied"), (ok, err_ok))
                    self.assertEqual((src / "p.kicad_sch").read_text(encoding="utf-8"), "(kicad_sch v2)\n")

    def test_bundled_examples_allowed_for_start_but_refused_for_source_apply(self):
        from kai import project, source_apply
        ex_pro = core.WORKBENCH / "examples" / "two-resistor" / "two_resistor.kicad_pro"
        self.assertTrue(ex_pro.is_file())
        self.assertIsNone(project.target_problem(ex_pro), "bundled examples/ must be allowed as read-only start input")
        self.assertIsNotNone(project.target_problem(core.WORKBENCH / "examples"), "examples/ root itself must remain refused")
        self.assertIsNotNone(project.target_problem(core.WORKBENCH / "tests"), "other workbench subdirs must remain refused")
        ex_meta = {
            "source_root": str(ex_pro.parents[1]),
            "copied_dirs": ["two-resistor"],
        }
        self.assertIsNone(project.source_root_problem(ex_meta), "read-only verify-source must accept bundled examples/")
        self.assertIsNotNone(project.source_root_problem({"source_root": str(ex_pro.parents[1]), "copied_dirs": []}))
        self.assertIsNotNone(project.source_root_problem({"source_root": str(ex_pro.parents[1]), "copied_dirs": ["../src"]}))
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            run_dir = runs / "20260101-000000-ex"
            run_dir.mkdir()
            (run_dir / "work" / "two-resistor").mkdir(parents=True)
            (run_dir / "reports").mkdir()
            core.write_json(run_dir / "run.json", {
                "name": run_dir.name, "kind": "project",
                "source_root": str(ex_pro.parents[1]), "project_rel_dir": "two-resistor", "project_name": "two_resistor",
                "copied_dirs": ["two-resistor"],
            })
            with mock.patch.object(runmod, "RUNS", runs):
                run = runmod.Run(run_dir)
                if os.name == "nt":
                    # Must hit source_apply's dedicated workbench guard (NOT source_root_problem!)
                    with self.assertRaisesRegex(ValueError, "refusing to source-apply into the workbench repository"):
                        source_apply.plan_apply(run, ["two-resistor/two_resistor.kicad_pro"], "overwrite example")

    def test_gate_pass_refuses_partial_citation_when_local_pdf_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "runs"
            run_dir = runs / "20260101-000000-partial-pdf"
            proj = run_dir / "work" / "proj"
            (proj / "datasheets").mkdir(parents=True)
            (run_dir / "reports").mkdir(parents=True)
            (run_dir / "analysis").mkdir(parents=True)
            (proj / "p.kicad_pro").write_text('{"erc": {"rule_severities": {}}}\n', encoding="utf-8")
            (proj / "p.kicad_sch").write_text('(kicad_sch (version 20250114))\n', encoding="utf-8")
            (proj / "datasheets" / "U1_PART.pdf").write_bytes(b"%PDF-1.7\n")
            (proj / "datasheets" / "TPS62840_D.pdf").write_bytes(b"%PDF-1.7\n")
            core.write_json(run_dir / "run.json", {
                "name": run_dir.name, "kind": "project",
                "source_root": str(root / "src"), "project_rel_dir": "proj", "project_name": "p",
                "copied_dirs": ["proj"],
            })
            core.write_json(run_dir / "reports" / "erc-work.json", {"sheets": []})
            for mpn, expected_pdf in (("U1_PART", "U1_PART.pdf"), ("TPS62840/D", "TPS62840_D.pdf")):
                core.write_json(run_dir / "analysis" / "deep_review.json", {
                    "findings": [{
                        "finding_id": "DR-001",
                        "severity": "info",
                        "summary": "unverified local pdf quote",
                        "evidence_checked": "partial",
                        "evidence": {"datasheet": [{"mpn": mpn, "page": 1, "quote": "fabricated"}]},
                    }],
                    "quarantined": [],
                })
                with mock.patch.object(runmod, "RUNS", runs):
                    run = runmod.Run(run_dir)
                    core.write_json(run_dir / "reports" / "deep-review-summary.json", {
                        "source": "kai review-merge",
                        "bound_inputs": exportmod.review_bound_inputs(run),
                        "verified": 1, "quarantined": 0,
                    })
                    rc, _, err = kai("gate", run_dir, "--status", "PASS", "--reason", "looks fine")
                self.assertEqual(rc, 2)
                self.assertIn("remained `partial`", err)
                self.assertIn(expected_pdf, err)


class DataRootAndPdfshimTest(unittest.TestCase):
    def test_data_root_defaults_outside_clean_checkout_and_detects_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean_wb = root / "clean-wb"
            clean_wb.mkdir()
            legacy_wb = root / "legacy-wb"
            (legacy_wb / "runs").mkdir(parents=True)
            fake_user = root / "user-local"
            with mock.patch.object(core, "_default_user_data_root", return_value=fake_user):
                got_clean, src_clean = core._data_root({}, {}, workbench=clean_wb)
                self.assertEqual(got_clean, fake_user)
                self.assertIn("user data directory", src_clean)
                got_legacy, src_legacy = core._data_root({}, {}, workbench=legacy_wb)
                self.assertEqual(got_legacy, legacy_wb)
                self.assertIn("legacy checkout", src_legacy)

    def test_pdfshim_cache_key_includes_extractor_version_and_private_shims(self):
        from kai import pdfshim
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "doc.pdf"
            sample.write_bytes(b"%PDF-1.7 sample")
            k1 = pdfshim._file_key(str(sample))
            with mock.patch.object(pdfshim, "EXTRACTOR_VERSION", "kai-pdfshim/999"):
                k2 = pdfshim._file_key(str(sample))
            self.assertNotEqual(k1, k2)
            shims = pdfshim.ensure_shims(root / "shims", Path(sys.executable))
            if os.name == "nt":
                has_native = (Path(sys.executable).resolve().parent / "kai-pdftotext.exe").is_file()
                expected = "pdftotext.exe" if has_native else "pdftotext.cmd"
                self.assertTrue((shims / expected).is_file())
                if has_native:
                    # Bare-name subprocess.run(['pdftotext', ...]) inside a child process whose
                    # PATH starts with `shims` (exactly how kicad-happy deep_review_gate.py runs)
                    # must resolve native pdftotext.exe without cmd.exe.
                    import subprocess
                    from pypdf import PdfWriter
                    real_pdf = root / "real.pdf"
                    w = PdfWriter()
                    w.add_blank_page(width=200, height=100)
                    with open(real_pdf, "wb") as fh:
                        w.write(fh)
                    env = {**os.environ, "PATH": str(shims) + os.pathsep + os.environ.get("PATH", ""),
                           "KAI_PDFTEXT_CACHE": str(root / "cache")}
                    probe = (
                        "import subprocess, sys; "
                        "r = subprocess.run(['pdftotext', '-f', '1', '-l', '1', sys.argv[1], '-'], "
                        "capture_output=True, text=True, timeout=30); "
                        "sys.stderr.write(r.stderr); sys.exit(r.returncode)"
                    )
                    res = subprocess.run([sys.executable, "-c", probe, str(real_pdf)],
                                         env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(res.returncode, 0, res.stderr)
            else:
                self.assertTrue((shims / "pdftotext").is_file())
            # Missing PDF and reversed page range return clean non-zero codes without unhandled tracebacks.
            self.assertEqual(pdfshim.pdftotext_main([str(root / "missing.pdf"), "-"]), 1)
            self.assertEqual(pdfshim.pdftotext_main(["-f", "3", "-l", "1", str(sample), "-"]), 99)


if __name__ == "__main__":
    unittest.main()
