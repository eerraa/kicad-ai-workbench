"""Unit tests for schematic summaries, netlists and review handoff (no KiCad needed)."""
import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai.kicad_scripts import netlist_diff  # noqa: E402
from kai import check_inputs, core, edit, project, report, schematic  # noqa: E402
from kai import run as runmod  # noqa: E402


def viol(sev, typ, desc="", items=(), excluded=False):
    v = {"severity": sev, "type": typ, "description": desc, "items": [{"description": d} for d in items]}
    if excluded:
        v["excluded"] = True
    return v


class SummarizeViolationReportTest(unittest.TestCase):
    def test_erc_sheets_counts_exclusions_and_item_cap(self):
        raw = {"kicad_version": "10.0.1", "ignored_checks": [{"key": "four_way_junction"}],
               "sheets": [{"path": "/", "violations": [
                   viol("error", "pin_not_connected", "Pin not connected", ["U1 pin 1"]),
                   viol("warning", "lib_symbol_issues", excluded=True)]},
                   {"path": "/sub/", "violations": [
                       viol("error", "pin_not_connected", "x", [f"i{n}" for n in range(6)]),
                       viol("warning", "label_dangling")]}]}
        s = schematic.summarize_violation_report(raw, "erc")
        self.assertEqual(s["kind"], "erc")
        self.assertEqual(s["kicad_version"], "10.0.1")
        self.assertEqual(s["by_severity"], {"error": 2, "warning": 1})
        self.assertEqual(s["by_type"], {"error:pin_not_connected": 2, "warning:label_dangling": 1})
        self.assertEqual(list(s["by_type"]), sorted(s["by_type"]))
        self.assertEqual(s["excluded_by_type"], {"lib_symbol_issues": 1})
        self.assertEqual(s["ignored_checks"], ["four_way_junction"])
        self.assertEqual([v["sheet"] for v in s["violations"]], ["/", "/sub/", "/sub/"])
        self.assertEqual(s["violations"][1]["items"], ["i0", "i1", "i2", "i3"])
        self.assertNotIn("unconnected_count", s)
        self.assertNotIn("parity_count", s)

    def test_drc_flat_violations_unconnected_and_parity(self):
        raw = {"violations": [viol("error", "clearance"), viol("error", "clearance"), viol("warning", "silk")],
               "unconnected_items": [
                   {"items": [{"description": "Pad 1 [VCC] of R1"}, {"description": "Pad 2 [GND] of R2"}]},
                   {"items": [{"description": "Track on F.Cu"}, {"description": "Pad 2 [GND] of R3"}]},
                   {"items": [{"description": "Track [VCC]"}]},
                   {"items": [{"description": "no net name"}]}],
               "schematic_parity": [{"type": "missing_footprint", "description": "C9 missing",
                                     "items": [{"description": f"d{n}"} for n in range(5)]}]}
        s = schematic.summarize_violation_report(raw, "drc")
        self.assertEqual(s["by_severity"], {"error": 2, "warning": 1})
        self.assertEqual(s["violations"][0]["sheet"], "")
        self.assertEqual(s["unconnected_count"], 4)
        self.assertEqual(s["unconnected_by_net"], {"VCC": 2, "GND": 1})
        self.assertEqual(list(s["unconnected_by_net"]), ["VCC", "GND"])  # most unconnected first
        self.assertEqual(s["parity_count"], 1)
        self.assertEqual(s["parity"], [{"type": "missing_footprint", "description": "C9 missing",
                                        "items": ["d0", "d1", "d2"]}])

    def test_empty_report(self):
        s = schematic.summarize_violation_report({}, "drc")
        self.assertEqual((s["by_severity"], s["violations"], s["unconnected_count"], s["parity_count"]),
                         ({}, [], 0, 0))


NETLIST_XML = """<?xml version="1.0" encoding="utf-8"?>
<export version="E">
  <components>
    <comp ref="R1">
      <value>10k</value>
      <footprint>Resistor_SMD:R_0402_1005Metric</footprint>
      <datasheet>~</datasheet>
      <fields>
        <field name="MPN">RC0402FR-0710KL</field>
        <field name="Manufacturer">Yageo</field>
      </fields>
      <libsource lib="Device" part="R" description="Resistor"/>
      <property name="Sheetname" value="Root"/>
    </comp>
    <comp ref="U1">
      <value>MCU</value>
      <libsource lib="MCU" part="X1"/>
      <property name="MPN" value="ABC-123"/>
      <property name="dnp"/>
      <property name="exclude_from_board"/>
    </comp>
  </components>
  <nets>
    <net code="1" name="GND" class="Power">
      <node ref="R1" pin="2" pintype="passive"/>
      <node ref="U1" pin="3" pinfunction="GND" pintype="power_in"/>
    </net>
    <net code="2" name="/LED">
      <node ref="R1" pin="1" pintype="passive"/>
    </net>
  </nets>
</export>
"""


class ParseNetlistTest(unittest.TestCase):
    def test_components_and_nets(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t, "n.xml")
            path.write_text(NETLIST_XML, encoding="utf-8")
            nl = schematic.parse_netlist(path)
        r1, u1 = nl["components"]
        self.assertEqual(
            {k: r1[k] for k in ("ref", "value", "footprint", "datasheet", "lib", "mpn",
                                "manufacturer", "dnp", "exclude_from_board")},
            {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0402_1005Metric",
             "datasheet": "~", "lib": "Device:R", "mpn": "RC0402FR-0710KL",
             "manufacturer": "Yageo", "dnp": False, "exclude_from_board": False},
        )
        self.assertEqual(r1["fields"], {"MPN": "RC0402FR-0710KL", "Manufacturer": "Yageo"})
        self.assertEqual((r1["exclude_from_bom"], r1["exclude_from_pos_files"]), (False, None))
        self.assertEqual((u1["footprint"], u1["mpn"], u1["manufacturer"], u1["dnp"], u1["exclude_from_board"]),
                         ("", "ABC-123", "", True, True))
        gnd, led = nl["nets"]
        self.assertEqual((gnd["name"], gnd["class"]), ("GND", "Power"))
        self.assertEqual(gnd["nodes"], [{"ref": "R1", "pin": "2", "function": "", "type": "passive"},
                                        {"ref": "U1", "pin": "3", "function": "GND", "type": "power_in"}])
        self.assertEqual((led["name"], led["class"], len(led["nodes"])), ("/LED", "", 1))

    def test_full_metadata_repeated_sheets_multi_unit_and_variants_isolation(self):
        xml = """<export version="E">
          <design>
            <sheet number="1" name="/" tstamps="/"><title_block><source>top.kicad_sch</source></title_block></sheet>
            <sheet number="2" name="/Ch1/" tstamps="/11111111-1111-1111-1111-111111111111/">
              <title_block><source>ch.kicad_sch</source></title_block>
            </sheet>
          </design>
          <components>
            <comp ref="U1">
              <value>LM358</value>
              <footprint>Package_SO:SOIC-8</footprint>
              <description>Dual OpAmp</description>
              <fields>
                <field name="LCSC">C7950</field>
                <field name="MPN">LM358DR</field>
                <field name="Manufacturer">TI</field>
              </fields>
              <variants>
                <variant name="alt">
                  <fields><field name="LCSC">C999999</field></fields>
                </variant>
              </variants>
              <libsource lib="Amplifier_Operational" part="LM358"/>
              <property name="exclude_from_bom"/>
              <property name="exclude_from_pos_files"/>
              <sheetpath names="/Ch1/" tstamps="/11111111-1111-1111-1111-111111111111/"/>
              <tstamps>bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa</tstamps>
            </comp>
            <comp ref="R101">
              <value>1k</value>
              <footprint>Resistor_SMD:R_0402</footprint>
              <fields><field name="LCSC">C11702</field></fields>
              <property name="dnp"/>
              <sheetpath names="/Ch2/" tstamps="/22222222-2222-2222-2222-222222222222/"/>
              <tstamps>cccccccc-cccc-cccc-cccc-cccccccccccc</tstamps>
            </comp>
          </components>
          <nets/>
        </export>"""
        with tempfile.TemporaryDirectory() as t:
            path = Path(t, "full.xml")
            path.write_text(xml, encoding="utf-8")
            nl = schematic.parse_netlist(path)
        self.assertEqual(len(nl["sheets"]), 2)
        u1, r101 = nl["components"]
        self.assertEqual(u1["fields"]["LCSC"], "C7950")
        self.assertEqual(u1["description"], "Dual OpAmp")
        self.assertEqual((u1["dnp"], u1["exclude_from_bom"], u1["exclude_from_board"], u1["exclude_from_pos_files"]),
                         (False, True, False, True))
        self.assertEqual(u1["sheetpath"], {"names": "/Ch1/", "tstamps": "/11111111-1111-1111-1111-111111111111/"})
        self.assertEqual(u1["tstamps"], ["bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"])
        self.assertEqual(u1["kiid_path"],
                         "/11111111-1111-1111-1111-111111111111/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        self.assertEqual(len(u1["kiid_paths"]), 2)
        self.assertEqual((r101["dnp"], r101["exclude_from_bom"], r101["exclude_from_board"]), (True, False, False))
        self.assertEqual(r101["kiid_path"],
                         "/22222222-2222-2222-2222-222222222222/cccccccc-cccc-cccc-cccc-cccccccccccc")


def comp(ref, footprint="F:P", mpn="M", dnp=False, exclude=False):
    return {"ref": ref, "footprint": footprint, "mpn": mpn, "dnp": dnp, "exclude_from_board": exclude}


def node(ref, pin, typ, function=""):
    return {"ref": ref, "pin": pin, "function": function, "type": typ}


class AnalyzeNetlistTest(unittest.TestCase):
    def test_findings(self):
        nl = {"components": [comp("R1"), comp("U1", footprint="", mpn=""), comp("C1", mpn="", dnp=True),
                             comp("TP1", footprint="", exclude=True)],
              "nets": [
                  {"name": "unconnected-(U1-NC-Pad5)", "nodes": [node("U1", "5", "no_connect", "NC")]},
                  {"name": "/LED", "nodes": [node("R1", "1", "passive")]},
                  {"name": "+5V", "nodes": [node("U1", "1", "power_out"), node("U2", "1", "power_out"),
                                            node("C1", "1", "passive")]},
                  {"name": "/SENSE", "nodes": [node("U1", "7", "input"), node("U2", "7", "input")]},
                  {"name": "/RAIL", "nodes": [node("U1", "8", "power_in"), node("R1", "2", "passive")]},
                  {"name": "/SIG", "nodes": [node("U1", "9", "output"), node("U2", "9", "input")]}]}
        a = schematic.analyze_netlist(nl)
        self.assertEqual((a["component_count"], a["net_count"]), (4, 6))
        self.assertEqual(a["dnp"], ["C1"])
        self.assertEqual(a["missing_footprint"], ["U1"])
        self.assertEqual(a["missing_mpn"], ["U1"])
        self.assertEqual(a["unconnected_pins_by_ref"], {"U1": ["5:NC(no_connect)"]})
        self.assertEqual(a["single_node_nets"], ["/LED -> R1.1:(passive)"])
        self.assertEqual(a["multiple_power_out"], [{"net": "+5V", "power_out_pins": ["U1.1", "U2.1"]}])
        self.assertEqual(a["input_only_nets"], ["/SENSE (input)"])
        self.assertEqual(a["power_nets"], ["+5V", "/RAIL"])


class ReviewMergeTest(unittest.TestCase):
    def _make_review_run(self, tmp: str) -> tuple[Path, Path]:
        root = Path(tmp) / "runs" / "review"
        parts = root / "analysis" / "deep_review.parts"
        parts.mkdir(parents=True)
        (root / "work" / "p").mkdir(parents=True)
        (root / "reports").mkdir()
        (root / "logs").mkdir()
        (root / "run.json").write_text(json.dumps({
            "name": "review", "created": "2026-01-01T00:00:00",
            "project_name": "p", "project_rel_dir": "p", "copied_dirs": ["p"],
            "source_project": str(Path(tmp) / "source" / "p.kicad_pro"), "accepted": [],
        }), encoding="utf-8")
        (root / "analysis" / "manifest.json").write_text('{"current":"analysis-1"}', encoding="utf-8")
        return root, parts

    def _run_merge(self, root: Path, fake_gate):
        self.addCleanup(core.set_active_run, None)
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="utf-8") as output, \
                mock.patch.object(runmod, "RUNS", root.parent), \
                mock.patch.object(schematic, "run_cmd", side_effect=fake_gate), \
                redirect_stdout(output):
            rc = schematic.cmd_review_merge(argparse.Namespace(run=str(root)))
            output.flush()
            text = raw.getvalue().decode("utf-8")
        return rc, json.loads(text)

    def test_pdf_filename_and_stem_reach_gate_as_same_mpn_without_rewriting_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, parts = self._make_review_run(tmp)
            part = parts / "power.json"
            part.write_text(json.dumps({"findings": [{
                "severity": "info", "summary": "Quoted operating limit",
                "evidence": {"components": ["U1"], "datasheet": [
                    {"mpn": "chip.rev1.pdf", "page": 1, "quote": "Operating limit"},
                    {"mpn": "chip.rev1", "page": 1, "quote": "Operating limit"},
                ]},
            }]}), encoding="utf-8")
            original_part = part.read_bytes()

            def gate_boundary(command, **kwargs):
                target = Path(command[2])
                merged = json.loads(target.read_text(encoding="utf-8"))
                citations = merged["findings"][0]["evidence"]["datasheet"]
                self.assertEqual([c["mpn"] for c in citations], ["chip.rev1", "chip.rev1"])
                merged["findings"][0]["finding_id"] = "DR-001"
                merged["findings"][0]["evidence_checked"] = "full"
                target.write_text(json.dumps(merged), encoding="utf-8")
                return 0, "deep_review gate: 1 verified (0 partial), 0 quarantined\n", "", 0.0

            rc, _ = self._run_merge(root, gate_boundary)
            self.assertEqual(rc, 0)
            self.assertEqual(part.read_bytes(), original_part)

    def test_review_merge_array_input_and_gate_publish_boundaries(self):
        finding_a = {"severity": "warning", "summary": "Decoupling cap distance",
                     "evidence": {"components": ["C1"], "datasheet": [{"mpn": "IC1", "page": 2, "quote": "close"}]}}
        finding_b = {"severity": "info", "summary": "Missing quote anchor", "evidence": {"components": ["U1"]}}

        def write_gated(target: Path, kept, quarantined):
            doc = json.loads(target.read_text(encoding="utf-8"))
            doc["findings"] = kept
            doc["quarantined"] = quarantined
            target.write_text(json.dumps(doc), encoding="utf-8")

        # 1. Top-level array part produces the same groups as dict part; report omits "(HTML-only sources)".
        groups_seen = []
        for shape, payload in (("dict", {"findings": [finding_a]}), ("array", [finding_a])):
            with self.subTest(input_shape=shape), tempfile.TemporaryDirectory() as tmp:
                root, parts = self._make_review_run(tmp)
                (parts / "power.json").write_text(json.dumps(payload), encoding="utf-8")

                def ok_gate(command, **kwargs):
                    target = Path(command[2])
                    doc = json.loads(target.read_text(encoding="utf-8"))
                    kept = [dict(doc["findings"][0], finding_id="DR-001", evidence_checked="partial")]
                    write_gated(target, kept, [])
                    return 0, "deep_review gate: 1 verified (1 partial), 0 quarantined\n", "", 0.0

                rc, out = self._run_merge(root, ok_gate)
                self.assertEqual(rc, 0)
                groups_seen.append(out["groups"])
                with mock.patch.object(runmod, "RUNS", root.parent), \
                        mock.patch.object(report, "tool_versions", return_value={}), \
                        redirect_stdout(io.StringIO()):
                    self.assertEqual(report.cmd_report(argparse.Namespace(run=str(root))), 0)
                md = (root / "reports" / "REPORT.md").read_text(encoding="utf-8")
                self.assertIn("partial evidence: 1", md)
                self.assertNotIn("(HTML-only sources)", md)
        self.assertEqual(groups_seen[0], groups_seen[1])

        # 2. rc=1 normal quarantine succeeds and publishes gated output.
        with self.subTest(case="rc1_quarantine"), tempfile.TemporaryDirectory() as tmp:
            root, parts = self._make_review_run(tmp)
            (parts / "power.json").write_text(json.dumps([finding_a, finding_b]), encoding="utf-8")

            def quarantine_gate(command, **kwargs):
                target = Path(command[2])
                doc = json.loads(target.read_text(encoding="utf-8"))
                kept = [dict(doc["findings"][0], finding_id="DR-001", evidence_checked="full")]
                quar = [dict(doc["findings"][1], quarantine_reason="no evidence source")]
                write_gated(target, kept, quar)
                return 1, "deep_review gate: 1 verified (0 partial), 1 quarantined\n", "", 0.0

            rc, out = self._run_merge(root, quarantine_gate)
            self.assertEqual(rc, 0)
            self.assertNotIn("error", out)
            self.assertEqual((out["verified"], len(out["quarantined"])), (1, 1))
            published = json.loads((root / "analysis" / "deep_review.json").read_text(encoding="utf-8"))
            self.assertEqual(len(published["findings"]), 1)
            self.assertEqual(len(published["quarantined"]), 1)

        # 3. Failures leave existing valid deep_review.json untouched, write summary error, return nonzero.
        def gate_rc2(command, **kwargs):
            return 2, "", "deep_review_gate: top-level shape invalid\n", 0.0

        def gate_rc1_no_completion(command, **kwargs):
            return 1, "", "Traceback (most recent call last):\nRuntimeError: crash\n", 0.0

        def gate_rc0_unverified(command, **kwargs):
            # Leaves merged findings unstamped (no finding_id / evidence_checked).
            return 0, "deep_review gate: 1 verified (0 partial), 0 quarantined\n", "", 0.0

        for name, fake_gate in (
            ("rc2", gate_rc2),
            ("rc1_missing_completion", gate_rc1_no_completion),
            ("rc0_unverified_output", gate_rc0_unverified),
        ):
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root, parts = self._make_review_run(tmp)
                (parts / "power.json").write_text(json.dumps({"findings": [finding_a]}), encoding="utf-8")
                official = root / "analysis" / "deep_review.json"
                previous = json.dumps({"schema_version": "1.0", "sentinel": "previous-valid"})
                official.write_text(previous, encoding="utf-8")

                rc, out = self._run_merge(root, fake_gate)
                self.assertNotEqual(rc, 0)
                self.assertEqual(official.read_text(encoding="utf-8"), previous)
                summary = json.loads((root / "reports" / "deep-review-summary.json").read_text(encoding="utf-8"))
                self.assertTrue(summary.get("error"))
                self.assertEqual(out.get("error"), summary["error"])
                with mock.patch.object(runmod, "RUNS", root.parent), \
                        mock.patch.object(report, "tool_versions", return_value={}), \
                        redirect_stdout(io.StringIO()):
                    self.assertEqual(report.cmd_report(argparse.Namespace(run=str(root))), 0)
                md = (root / "reports" / "REPORT.md").read_text(encoding="utf-8")
                self.assertIn("FAILED", md)
                self.assertIn(summary["error"], md)


def _comp_xml(ref: str, value: str, fp: str, fields: dict[str, str] | None = None,
              props: dict[str, str] | None = None) -> str:
    f_xml = "".join(f'<field name="{k}">{v}</field>' for k, v in (fields or {}).items())
    p_xml = "".join(f'<property name="{k}" value="{v}"/>' for k, v in (props or {}).items())
    return (f'<comp ref="{ref}"><value>{value}</value><footprint>{fp}</footprint>'
            f'<fields>{f_xml}</fields>{p_xml}</comp>')


def _net_xml(code: int, name: str, nodes: list[tuple[str, str]]) -> str:
    n_xml = "".join(f'<node ref="{r}" pin="{p}" pintype="passive"/>' for r, p in nodes)
    return f'<net code="{code}" name="{name}">{n_xml}</net>'


def _build_netlist_xml(comps: list[str], nets: list[str]) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?><export version="E">'
            f'<components>{"".join(comps)}</components><nets>{"".join(nets)}</nets></export>\n')


class NetlistDiffAndProcurementTest(unittest.TestCase):
    def _make_run(self, tmp: str) -> Path:
        root = Path(tmp) / "runs" / "c2"
        for tree in ("original", "work"):
            pdir = root / tree / "p"
            pdir.mkdir(parents=True)
            (pdir / "p.kicad_pro").write_text("{}", encoding="utf-8")
            (pdir / "p.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")
        (root / "reports").mkdir()
        (root / "logs").mkdir()
        (root / "run.json").write_text(json.dumps({
            "name": "c2", "created": "2026-01-01T00:00:00",
            "project_name": "p", "project_rel_dir": "p", "copied_dirs": ["p"],
            "source_project": str(Path(tmp) / "source" / "p.kicad_pro"),
            "tools": {"kicad_cli": "10.0.1"}, "accepted": [],
        }), encoding="utf-8")
        return root

    def test_a_net_change_of_one_of_several_pins_with_the_same_number(self):
        def netlist(**nets):
            return {"nets": [{"name": name.replace("nc", "unconnected-(J1-MP)"),
                              "nodes": [dict(zip(("ref", "pin"), p.split("."))) for p in pins.split()]}
                             for name, pins in nets.items()]}
        rest = {"R": "R1.1 R1.2", "S": "R3.1 R3.2"}
        old = netlist(**rest, A="J1.MP R4.1", GND="J1.MP R2.1")
        cases = {"moved": (netlist(**rest, A="R4.1", B="J1.MP R5.1", GND="J1.MP R2.1"), ["A", "GND"], ["B", "GND"]),
                 "one left": (netlist(**rest, A="R4.1", GND="J1.MP R2.1"), ["A", "GND"], "GND"),
                 "unconnected": (netlist(**rest, A="R4.1", GND="J1.MP R2.1", nc="J1.MP"), ["A", "GND"], ["<NC>", "GND"]),
                 "none left": (netlist(**rest, A="R4.1", GND="R2.1"), ["A", "GND"], None)}
        for name, (new, before, after) in cases.items():
            with self.subTest(name):
                self.assertEqual(schematic.diff_netlists(old, new)["pins_reconnected"]["J1.MP"],
                                 {"old": before, "new": after})
        text = schematic.format_netlist_diff(schematic.diff_netlists(old, cases["moved"][0]))
        self.assertIn("  A, GND -> B, GND: J1.MP", text.splitlines())
        for same in (dict(old, nets=old["nets"][::-1]), netlist(**rest, A2="J1.MP R4.1", GND="J1.MP R2.1")):
            self.assertEqual(schematic.diff_netlists(old, same)["pins_reconnected"], {})  # another order or name

    def test_netlist_diff_mpn_lcsc_cache_v4_and_connectivity_partitions(self):
        # Partitioned old/new netlist pair covering:
        # 1. GND new pin, 2. pure rename CLK->SCK, 3. pin move & partial swap, 4. split & merge,
        # 5. NC->singleton (+ unchanged NC), 6. unchanged-name anonymous net Net-(C1-Pad1) change (+ stable anon),
        # 7. full pin swap between two named nets PAIR_P/PAIR_N,
        # plus MPN aliases (XML, sexpr, v3 cache invalidation) and LCSC dedicated-over-vendor + counterexamples.
        old_comps = [
            _comp_xml("U1", "MCU", "QFP:64",
                      fields={"Manufacturer Part Number": "STM32F405RGT6", "Vendor Part Number": "LCSC C15742"}),
            _comp_xml("U2", "LED", "LED:5050",
                      fields={"Mfr Part #": "WS2812B-V5", "Vendor Part Number": "DigiKey 1528-1104-ND"}),
            _comp_xml("U3", "REG", "SO:8",
                      fields={"Vendor Part Number": "LCSC C132604"}, props={"LCSC": "C11111"}),
            _comp_xml("R1", "10k", "R:0402"),
            _comp_xml("R2", "10k", "R:0402"),
            _comp_xml("R3", "10k", "R:0402"),
            _comp_xml("R4", "10k", "R:0402"),
            _comp_xml("R5", "10k", "R:0402"),
            _comp_xml("C1", "100n", "C:0402"),
            _comp_xml("C2", "100n", "C:0402"),
        ]
        new_comps = [
            _comp_xml("U1", "MCU", "QFP:64",
                      fields={"Manufacturer Part Number": "STM32F407VGT6", "Vendor Part Number": "LCSC C15742"}),
            _comp_xml("U2", "LED", "LED:5050",
                      fields={"Mfr Part #": "WS2812B-V5", "Vendor Part Number": "C999999"}),
            _comp_xml("U3", "REG", "SO:8",
                      fields={"Vendor Part Number": "LCSC C132604 / DigiKey 123"}),
            _comp_xml("R1", "10k", "R:0402"),
            _comp_xml("R2", "10k", "R:0402"),
            _comp_xml("R3", "10k", "R:0402"),
            _comp_xml("R4", "10k", "R:0402"),
            _comp_xml("R5", "10k", "R:0402"),
            _comp_xml("C1", "100n", "C:0402"),
            _comp_xml("C2", "100n", "C:0402"),
            _comp_xml("TP_GND", "TP", "TP:1"),
        ]
        old_nets = [
            _net_xml(1, "GND", [("U1", "10"), ("U2", "10"), ("C1", "2"), ("R1", "2")]),
            _net_xml(2, "CLK", [("U1", "1"), ("U2", "1")]),
            _net_xml(3, "NET_A", [("U1", "2"), ("R1", "1"), ("R2", "1")]),
            _net_xml(4, "NET_B", [("U1", "3"), ("R3", "1")]),
            _net_xml(5, "UART_TX", [("U1", "4"), ("U2", "4")]),
            _net_xml(6, "UART_RX", [("U1", "5"), ("U2", "5")]),
            _net_xml(7, "BUS_S", [("U3", "1"), ("U3", "2"), ("R4", "1"), ("R4", "2")]),
            _net_xml(8, "MRG_1", [("U3", "3"), ("R3", "2")]),
            _net_xml(9, "MRG_2", [("U3", "4"), ("R2", "2")]),
            _net_xml(10, "unconnected-(U2-Pad6)", [("U2", "6")]),
            _net_xml(11, "unconnected-(U2-Pad7)", [("U2", "7")]),
            _net_xml(12, "Net-(C1-Pad1)", [("C1", "1"), ("R5", "1")]),
            _net_xml(13, "unconnected-(R5-Pad2)", [("R5", "2")]),
            _net_xml(14, "Net-(C2-Pad1)", [("C2", "1"), ("C2", "2")]),
            _net_xml(15, "PAIR_P", [("U1", "8"), ("U2", "8")]),
            _net_xml(16, "PAIR_N", [("U1", "9"), ("U2", "9")]),
        ]
        new_nets = [
            _net_xml(1, "GND", [("U1", "10"), ("U2", "10"), ("C1", "2"), ("R1", "2"), ("TP_GND", "1")]),
            _net_xml(2, "SCK", [("U1", "1"), ("U2", "1")]),
            _net_xml(3, "NET_A", [("U1", "2"), ("R1", "1")]),
            _net_xml(4, "NET_B", [("U1", "3"), ("R3", "1"), ("R2", "1")]),
            _net_xml(5, "UART_TX", [("U1", "4"), ("U2", "5")]),
            _net_xml(6, "UART_RX", [("U1", "5"), ("U2", "4")]),
            _net_xml(7, "BUS_S", [("U3", "1"), ("U3", "2")]),
            _net_xml(8, "BUS_S2", [("R4", "1"), ("R4", "2")]),
            _net_xml(9, "MRG_1", [("U3", "3"), ("R3", "2"), ("U3", "4"), ("R2", "2")]),
            _net_xml(10, "SOLO_SIG", [("U2", "6")]),
            _net_xml(11, "unconnected-(U2-NC-Pad7)", [("U2", "7")]),
            _net_xml(12, "Net-(C1-Pad1)", [("C1", "1"), ("R5", "2")]),
            _net_xml(13, "unconnected-(R5-Pad1)", [("R5", "1")]),
            _net_xml(14, "Net-(C2-Pad1)", [("C2", "1"), ("C2", "2")]),
            _net_xml(15, "PAIR_P", [("U1", "9"), ("U2", "9")]),
            _net_xml(16, "PAIR_N", [("U1", "8"), ("U2", "8")]),
        ]
        old_xml_text = _build_netlist_xml(old_comps, old_nets)
        new_xml_text = _build_netlist_xml(new_comps, new_nets)

        expected_pins = {
            "TP_GND.1": {"old": None, "new": "GND"},
            "R2.1": {"old": "NET_A", "new": "NET_B"},
            "U2.4": {"old": "UART_TX", "new": "UART_RX"},
            "U2.5": {"old": "UART_RX", "new": "UART_TX"},
            "R4.1": {"old": "BUS_S", "new": "BUS_S2"},
            "R4.2": {"old": "BUS_S", "new": "BUS_S2"},
            "U3.4": {"old": "MRG_2", "new": "MRG_1"},
            "R2.2": {"old": "MRG_2", "new": "MRG_1"},
            "U2.6": {"old": "<NC>", "new": "SOLO_SIG"},
            "C1.1": {"old": "Net-(C1-Pad1)", "new": "Net-(C1-Pad1)"},
            "R5.1": {"old": "Net-(C1-Pad1)", "new": "<NC>"},
            "R5.2": {"old": "<NC>", "new": "Net-(C1-Pad1)"},
            "U1.8": {"old": "PAIR_P", "new": "PAIR_N"},
            "U2.8": {"old": "PAIR_P", "new": "PAIR_N"},
            "U1.9": {"old": "PAIR_N", "new": "PAIR_P"},
            "U2.9": {"old": "PAIR_N", "new": "PAIR_P"},
        }
        expected_changed = {
            "U1": [
                {"value": "MCU", "footprint": "QFP:64", "mpn": "STM32F405RGT6", "lcsc": "C15742", "manufacturer": "", "dnp": False},
                {"value": "MCU", "footprint": "QFP:64", "mpn": "STM32F407VGT6", "lcsc": "C15742", "manufacturer": "", "dnp": False},
            ],
            "U3": [
                {"value": "REG", "footprint": "SO:8", "mpn": "", "lcsc": "C11111", "manufacturer": "", "dnp": False},
                {"value": "REG", "footprint": "SO:8", "mpn": "", "lcsc": "", "manufacturer": "", "dnp": False},
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(core.set_active_run, None)
            root = self._make_run(tmp)
            old_xml = Path(tmp, "old.xml")
            new_xml = Path(tmp, "new.xml")
            old_xml.write_text(old_xml_text, encoding="utf-8")
            new_xml.write_text(new_xml_text, encoding="utf-8")

            # 1. XML & S-expression parsing: MPN aliases + LCSC dedicated-over-vendor & counterexamples.
            with self.subTest("xml_and_sexpr_mpn_lcsc"):
                old_parsed = {c["ref"]: c for c in schematic.parse_netlist(old_xml)["components"]}
                new_parsed = {c["ref"]: c for c in schematic.parse_netlist(new_xml)["components"]}
                self.assertEqual((old_parsed["U1"]["mpn"], old_parsed["U1"]["lcsc"]), ("STM32F405RGT6", "C15742"))
                self.assertEqual((new_parsed["U1"]["mpn"], new_parsed["U1"]["lcsc"]), ("STM32F407VGT6", "C15742"))
                self.assertEqual((old_parsed["U2"]["mpn"], old_parsed["U2"]["lcsc"]), ("WS2812B-V5", ""))
                self.assertEqual((new_parsed["U2"]["mpn"], new_parsed["U2"]["lcsc"]), ("WS2812B-V5", ""))
                self.assertEqual((old_parsed["U3"]["lcsc"], new_parsed["U3"]["lcsc"]), ("C11111", ""))

                sexpr = Path(tmp, "new.net")
                sexpr.write_text(
                    '(export (version "E") (components'
                    '  (comp (ref "U1") (value "MCU") (footprint "QFP:64")'
                    '    (fields (field (name "Manufacturer Part Number") "STM32F407VGT6")'
                    '            (field (name "Vendor Part Number") "LCSC C15742")))'
                    '  (comp (ref "U2") (value "LED") (footprint "LED:5050")'
                    '    (fields (field (name "Mfr Part #") "WS2812B-V5")'
                    '            (field (name "Vendor Part Number") "C999999")))'
                    '  (comp (ref "U3") (value "REG") (footprint "SO:8")'
                    '    (fields (field (name "Vendor Part Number") "LCSC C132604"))'
                    '    (property (name "LCSC") (value "C11111")))'
                    '  (comp (ref "U4") (value "AMP") (footprint "SO:8")'
                    '    (fields (field (name "Vendor Part Number") "LCSC C132604 / DigiKey 123")))'
                    ') (nets))\n',
                    encoding="utf-8",
                )
                sp = {c["ref"]: c for c in schematic.parse_sexpr_netlist(sexpr)["components"]}
                self.assertEqual((sp["U1"]["mpn"], sp["U1"]["lcsc"]), ("STM32F407VGT6", "C15742"))
                self.assertEqual((sp["U2"]["mpn"], sp["U2"]["lcsc"]), ("WS2812B-V5", ""))
                self.assertEqual(sp["U3"]["lcsc"], "C11111")
                self.assertEqual(sp["U4"]["lcsc"], "")

            # 2. v3 cache hit invalidation: pre-seeded netlist:v3:work cache must miss and upgrade to v4.
            with self.subTest("v3_cache_invalidated_to_v4"):
                with mock.patch.object(runmod, "RUNS", root.parent):
                    run = runmod.Run.resolve(str(root))
                    v3_key = check_inputs.key(check_inputs.run_manifest(run, "netlist"), "netlist:v3:work")
                    project.store(run, "netlist-work", v3_key, {"component_count": 1, "missing_mpn": ["U1"]})
                    core.write_json(run.reports / "netlist-work.parsed.json", {"components": [{"ref": "U1", "mpn": ""}], "nets": []})

                    calls = []
                    def fake_export(cmd, **_kw):
                        calls.append(cmd)
                        out_p = Path(cmd[cmd.index("--output") + 1])
                        out_p.write_text(new_xml_text if "work" in out_p.name else old_xml_text, encoding="utf-8")
                        return 0, "", "", 0.0

                    with mock.patch.object(schematic, "run_cmd", side_effect=fake_export):
                        s1 = schematic.run_netlist(run, "work", force=False)
                        s2 = schematic.run_netlist(run, "work", force=False)
                        schematic.run_netlist(run, "original", force=False)
                    self.assertFalse(s1.get("cached"))
                    self.assertTrue(s2.get("cached"))
                    self.assertEqual(len(calls), 2)  # work once (upgraded from v3 to v4), original once
                    self.assertNotIn("U1", s1["missing_mpn"])
                    self.assertNotIn("U2", s1["missing_mpn"])
                    # A review plan binds these bytes: a netlist without the property must not change them.
                    parsed = core.read_json(run.reports / "netlist-work.parsed.json")
                    self.assertEqual({c["exclude_from_pos_files"] for c in parsed["components"]}, {False})

            # 3. kai diff (in-process), edit --check, and standalone netlist_diff.py all agree identically.
            with self.subTest("diff_edit_check_and_cli_agree"):
                with mock.patch.object(runmod, "RUNS", root.parent):
                    run = runmod.Run.resolve(str(root))

                    # kai diff --json must run in-process without spawning netlist_diff.py via run_cmd.
                    raw = io.BytesIO()
                    with io.TextIOWrapper(raw, encoding="utf-8") as buf, \
                            mock.patch.object(schematic, "run_netlist"), \
                            mock.patch.object(schematic, "run_cmd", side_effect=AssertionError("subprocess forbidden")), \
                            redirect_stdout(buf):
                        rc = schematic.cmd_diff(argparse.Namespace(run=str(root), json=True))
                        buf.flush()
                        diff_cli_out = json.loads(raw.getvalue().decode("utf-8"))
                    self.assertEqual(rc, 0)
                    diff_res = {k: diff_cli_out[k] for k in ("components_added", "components_removed",
                                                             "components_changed", "pins_reconnected")}

                    # edit.schematic_edit_check on the exact same old/new XML pair.
                    stage_root = root / "scratch" / "edit" / "e1"
                    (stage_root / "p").mkdir(parents=True)
                    (stage_root / "p" / "p.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")

                    def fake_edit_cmd(cmd, **_kw):
                        out_p = Path(cmd[cmd.index("--output") + 1])
                        if "erc" in cmd:
                            out_p.write_text('{"violations": []}', encoding="utf-8")
                        else:
                            out_p.write_text(old_xml_text if out_p.name == "netlist-work.xml" else new_xml_text,
                                             encoding="utf-8")
                        return 0, "", "", 0.0

                    with mock.patch.object(edit, "run_cmd", side_effect=fake_edit_cmd):
                        _erc, edit_diff_rep, blocking = edit.schematic_edit_check(run, stage_root, root / "reports" / "edit-e1")
                    self.assertEqual(blocking, [])
                    edit_res = {k: edit_diff_rep[k] for k in ("components_added", "components_removed",
                                                              "components_changed", "pins_reconnected")}

                    # Standalone scripts/netlist_diff.py CLI.
                    nd_json = Path(tmp, "nd.json")
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(netlist_diff.main([str(old_xml), str(new_xml), "--json", str(nd_json)]), 0)
                    nd_res = json.loads(nd_json.read_text(encoding="utf-8"))

                    expected_all = {
                        "components_added": ["TP_GND"],
                        "components_removed": [],
                        "components_changed": expected_changed,
                        "pins_reconnected": expected_pins,
                    }
                    self.assertEqual(diff_res, expected_all)
                    self.assertEqual(edit_res, expected_all)
                    self.assertEqual(nd_res, expected_all)

            # 4. kai final format preserved (name-based pins_changed, 4-tuple components_changed, procurement_changed)
            #    and pure rename CLK->SCK yields pins_reconnected={} with final.pins_changed["U1.1"]=["CLK","SCK"].
            with self.subTest("final_format_and_pure_rename"):
                with mock.patch.object(runmod, "RUNS", root.parent):
                    run = runmod.Run.resolve(str(root))
                    fin = report._netlist_diff(run)
                    self.assertEqual(fin["pins_changed"]["U1.1"], ["CLK", "SCK"])
                    self.assertEqual(fin["components_changed"]["U1"], [
                        ("MCU", "QFP:64", "STM32F405RGT6", False),
                        ("MCU", "QFP:64", "STM32F407VGT6", False),
                    ])
                    self.assertEqual(fin["procurement_changed"]["U1"], [
                        {"mpn": "STM32F405RGT6", "lcsc": "C15742", "manufacturer": ""},
                        {"mpn": "STM32F407VGT6", "lcsc": "C15742", "manufacturer": ""},
                    ])
                    self.assertEqual(fin["procurement_changed"]["U3"], [
                        {"mpn": "", "lcsc": "C11111", "manufacturer": ""},
                        {"mpn": "", "lcsc": "", "manufacturer": ""},
                    ])

                    # Pure rename pair alone: pins_reconnected == {}, final.pins_changed["U1.1"] == ["CLK", "SCK"].
                    p_old = Path(tmp, "rename_old.xml")
                    p_new = Path(tmp, "rename_new.xml")
                    p_old.write_text(_build_netlist_xml(
                        [_comp_xml("U1", "IC", "SO:8"), _comp_xml("U2", "IC", "SO:8")],
                        [_net_xml(1, "CLK", [("U1", "1"), ("U2", "1")])],
                    ), encoding="utf-8")
                    p_new.write_text(_build_netlist_xml(
                        [_comp_xml("U1", "IC", "SO:8"), _comp_xml("U2", "IC", "SO:8")],
                        [_net_xml(1, "SCK", [("U1", "1"), ("U2", "1")])],
                    ), encoding="utf-8")
                    p_out = Path(tmp, "rename_nd.json")
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(netlist_diff.main([str(p_old), str(p_new), "--json", str(p_out)]), 0)
                    self.assertEqual(json.loads(p_out.read_text(encoding="utf-8"))["pins_reconnected"], {})


class DatasheetsManifestAndFallbackTest(unittest.TestCase):
    def _make_run(self, tmp: str) -> Path:
        root = Path(tmp) / "runs" / "c4"
        (root / "work" / "p").mkdir(parents=True)
        (root / "reports").mkdir()
        (root / "logs").mkdir()
        (root / "run.json").write_text(json.dumps({
            "name": "c4", "created": "2026-01-01T00:00:00",
            "project_name": "p", "project_rel_dir": "p", "copied_dirs": ["p"],
            "source_project": str(Path(tmp) / "source" / "p.kicad_pro"), "accepted": [],
        }), encoding="utf-8")
        return root

    def _run_ds(self, root: Path, cache: Path, fake_fetch, *, refs=None, refresh=False) -> dict:
        self.addCleanup(core.set_active_run, None)
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="utf-8") as buf, \
                mock.patch.object(runmod, "RUNS", root.parent), \
                mock.patch.object(schematic, "DS_CACHE", cache), \
                mock.patch.object(schematic, "run_netlist", lambda run, target: None), \
                mock.patch.object(schematic, "_fetch_pdf", side_effect=fake_fetch), \
                mock.patch.object(schematic, "_pdf_pages", return_value=4), \
                redirect_stdout(buf):
            rc = schematic.cmd_datasheets(argparse.Namespace(run=str(root), refs=refs, refresh=refresh))
            buf.flush()
            text = raw.getvalue().decode("utf-8")
        self.assertEqual(rc, 0)
        return json.loads(text)

    def test_refs_scoped_rebuild_rebinds_refs_and_preserves_valid_prior_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_run(tmp)
            cache = Path(tmp) / "cache"
            cache.mkdir()
            core.write_json(cache / "sources.json", {
                "MPN-OLD": "https://vendor.example/old.pdf",
                "MPN-NEW": "https://vendor.example/new.pdf",
                "MPN-KEEP": "https://vendor.example/keep.pdf",
                "MPN-DROP": "https://vendor.example/drop.pdf",
            })

            def fake_fetch(url: str, dest: Path) -> dict:
                data = f"%PDF-1.7 {url}".encode("utf-8")
                core.write_bytes(dest, data)
                return {"ok": True, "bytes": len(data)}

            nl_path = root / "reports" / "netlist-work.parsed.json"
            core.write_json(nl_path, {"components": [
                {"ref": "U1", "value": "IC", "mpn": "MPN-OLD", "dnp": False, "datasheet": "~"},
                {"ref": "U2", "value": "IC", "mpn": "MPN-OLD", "dnp": False, "datasheet": "~"},
                {"ref": "U3", "value": "REG", "mpn": "MPN-KEEP", "dnp": False, "datasheet": "~"},
                {"ref": "U4", "value": "OPT", "mpn": "MPN-DROP", "dnp": False, "datasheet": "~"},
            ], "nets": []})

            out1 = self._run_ds(root, cache, fake_fetch)
            self.assertEqual((out1["available"], out1["missing"]), (3, []))
            proj_ds = root / "work" / "p" / "datasheets"
            man1 = core.read_json(proj_ds / "manifest.json")["components"]
            self.assertEqual(man1["MPN-OLD"]["refs"], ["U1", "U2"])
            old_sha, old_src = man1["MPN-OLD"]["sha256"], man1["MPN-OLD"]["source"]
            keep_sha, keep_src = man1["MPN-KEEP"]["sha256"], man1["MPN-KEEP"]["source"]

            # Mutate shared cache metadata for MPN-KEEP to verify unrefreshed run file keeps its own hash/source.
            cm = core.read_json(cache / "manifest.json")
            cm["components"]["MPN-KEEP"]["source"] = "https://vendor.example/keep-v2.pdf"
            cm["components"]["MPN-KEEP"]["sha256"] = "0" * 64
            core.write_json(cache / "manifest.json", cm)

            # U1 switches MPN-OLD -> MPN-NEW (via alias field to verify lookup_mpn reuse); U4 becomes DNP.
            core.write_json(nl_path, {"components": [
                {"ref": "U1", "value": "IC", "mpn": "", "fields": {"Manufacturer Part Number": "MPN-NEW"},
                 "dnp": False, "datasheet": "~"},
                {"ref": "U2", "value": "IC", "mpn": "MPN-OLD", "dnp": False, "datasheet": "~"},
                {"ref": "U3", "value": "REG", "mpn": "MPN-KEEP", "dnp": False, "datasheet": "~"},
                {"ref": "U4", "value": "OPT", "mpn": "MPN-DROP", "dnp": True, "datasheet": "~"},
            ], "nets": []})

            out2 = self._run_ds(root, cache, fake_fetch, refs="U1")
            self.assertEqual(out2["available"], 1)
            self.assertEqual(out2["missing"], [])
            self.assertEqual(list(out2["results"]), ["MPN-NEW"])
            self.assertEqual(out2["skipped_no_mpn"], [])

            man2 = core.read_json(proj_ds / "manifest.json")["components"]
            self.assertEqual(set(man2), {"MPN-NEW", "MPN-OLD", "MPN-KEEP"})
            self.assertEqual(man2["MPN-NEW"]["refs"], ["U1"])
            self.assertEqual(man2["MPN-OLD"]["refs"], ["U2"])
            self.assertEqual((man2["MPN-OLD"]["sha256"], man2["MPN-OLD"]["source"]), (old_sha, old_src))
            self.assertEqual(man2["MPN-KEEP"]["refs"], ["U3"])
            self.assertEqual((man2["MPN-KEEP"]["sha256"], man2["MPN-KEEP"]["source"]), (keep_sha, keep_src))

    def test_value_fallback_uses_curated_keys_only_and_skips_url_only_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_run(tmp)
            cache = Path(tmp) / "cache"
            cache.mkdir()
            cached_pdf = cache / "CURATED-CACHED.pdf"
            cached_pdf.write_bytes(b"%PDF-1.7 managed-cache")
            core.write_json(cache / "sources.json", {
                "CURATED-SRC": "https://vendor.example/curated-src.pdf",
                "CURATED-FAIL": "https://vendor.example/broken.pdf",
            })
            core.write_json(cache / "manifest.json", {"components": {
                "CURATED-CACHED": {
                    "file": "CURATED-CACHED.pdf", "source": "https://vendor.example/cached.pdf",
                    "sha256": core.sha256_file(cached_pdf), "pages": 2,
                },
                "STALE-CACHE": {
                    "file": "STALE-CACHE.pdf", "source": "https://vendor.example/stale.pdf",
                    "sha256": "deadbeef", "pages": 1,
                },
            }})

            fetched_urls = []
            def fake_fetch(url: str, dest: Path) -> dict:
                fetched_urls.append(url)
                if "broken" in url:
                    return {"ok": False, "error": "HTTP 404"}
                data = f"%PDF-1.7 {url}".encode("utf-8")
                core.write_bytes(dest, data)
                return {"ok": True, "bytes": len(data)}

            nl_path = root / "reports" / "netlist-work.parsed.json"
            core.write_json(nl_path, {"components": [
                {"ref": "U1", "value": "CURATED-SRC", "mpn": "", "dnp": False,
                 "datasheet": "https://other.example/wrong1.pdf"},
                {"ref": "U2", "value": "CURATED-CACHED", "mpn": "", "dnp": False,
                 "datasheet": "https://other.example/wrong2.pdf"},
                {"ref": "U3", "value": "CURATED-FAIL", "mpn": "", "dnp": False,
                 "datasheet": "https://other.example/fallback.pdf"},
                {"ref": "U4", "value": "GENERIC-IC", "mpn": "", "dnp": False,
                 "datasheet": "https://untrusted.example/u4.pdf"},
                {"ref": "U5", "value": "STALE-CACHE", "mpn": "", "dnp": False,
                 "datasheet": "https://untrusted.example/u5.pdf"},
                {"ref": "R1", "value": "10k", "mpn": "", "dnp": False, "datasheet": "~"},
            ], "nets": []})

            out = self._run_ds(root, cache, fake_fetch)
            self.assertEqual(fetched_urls, [
                "https://vendor.example/broken.pdf",
                "https://vendor.example/curated-src.pdf",
            ])
            self.assertEqual(out["available"], 2)
            self.assertEqual(out["missing"], ["CURATED-FAIL"])
            self.assertEqual(out["skipped_no_mpn"], [
                {"ref": "U4", "value": "GENERIC-IC", "url": "https://untrusted.example/u4.pdf"},
                {"ref": "U5", "value": "STALE-CACHE", "url": "https://untrusted.example/u5.pdf"},
            ])
            self.assertEqual(out["no_mpn_or_url"], ["R1"])
            man = core.read_json(root / "work" / "p" / "datasheets" / "manifest.json")["components"]
            self.assertEqual(set(man), {"CURATED-SRC", "CURATED-CACHED"})
            self.assertEqual(man["CURATED-SRC"]["refs"], ["U1"])
            self.assertEqual(man["CURATED-CACHED"]["refs"], ["U2"])
            self.assertEqual(sorted(p.name for p in cache.glob("*.pdf")),
                             ["CURATED-CACHED.pdf", "CURATED-SRC.pdf"])


if __name__ == "__main__":
    unittest.main()
