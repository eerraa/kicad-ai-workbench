"""kailib.rules.rule_relaxations on synthetic KiCad 10 style .kicad_pro/.kicad_dru pairs."""
import copy
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import rules  # noqa: E402
from kai.rules import KICAD10_DEFAULTS, rule_relaxations  # noqa: E402

U1, U2, Z = "11111111-2222-3333-4444-555555555555", "66666666-7777-8888-9999-000000000000", \
    "00000000-0000-0000-0000-000000000000"


def base_project() -> dict:
    """Same layout as a KiCad 10 project file (key names and exclusion format from a real board)."""
    pin_map = [[0] * 12 for _ in range(12)]
    pin_map[1][1] = 2  # Output/Output: error
    pin_map[3][1] = pin_map[1][3] = 1  # Tri-state/Output: warning
    return {
        "board": {"design_settings": {
            "defaults": {"copper_text_size_h": 1.5},
            "drc_exclusions": [[f"footprint_type_mismatch|146446875|109537500|{U1}|{Z}", "approved MX switch"]],
            "meta": {"version": 2},
            "rule_severities": {"clearance": "error", "silk_overlap": "warning", "hole_clearance": "ignore"},
            "rules": {"max_error": 0.005, "min_clearance": 0.15, "min_track_width": 0.15, "min_resolved_spokes": 2},
            "track_widths": [0.0, 0.2],
        }},
        "erc": {"erc_exclusions": [], "meta": {"version": 0}, "pin_map": pin_map,
                "rule_severities": {"pin_not_connected": "error", "similar_labels": "warning",
                                    "single_global_label": "ignore"}},
        "net_settings": {
            "classes": [{"name": "Default", "clearance": 0.15, "track_width": 0.2, "via_diameter": 0.6},
                        {"name": "Power", "clearance": 0.2, "track_width": 0.5, "via_diameter": 0.8}],
            "meta": {"version": 5}, "netclass_assignments": None,
            "netclass_patterns": [{"netclass": "Power", "pattern": "VBAT"}]},
    }


class Compare(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)
        self.base = base_project()
        self.cand = copy.deepcopy(self.base)

    def compare(self, base_dru=None, cand_dru=None):
        for name, data in (("base", self.base), ("cand", self.cand)):
            (self.dir / f"{name}.kicad_pro").write_text(json.dumps(data), encoding="utf-8")
        for name, text in (("base", base_dru), ("cand", cand_dru)):
            if text is not None:
                (self.dir / f"{name}.kicad_dru").write_text(text, encoding="utf-8")
        before = sorted((p.name, p.stat().st_mtime_ns) for p in self.dir.iterdir())
        res = rule_relaxations(self.dir / "base.kicad_pro", self.dir / "base.kicad_dru",
                               self.dir / "cand.kicad_pro", self.dir / "cand.kicad_dru")
        self.assertEqual(sorted((p.name, p.stat().st_mtime_ns) for p in self.dir.iterdir()), before)  # pure
        return res

    def assertOnly(self, res, relaxed=(), changed=()):
        self.assertEqual((res["relaxed"], res["changed"]), (list(relaxed), list(changed)))


class RuleRelaxationsTest(Compare):
    def test_identical_is_clean(self):
        self.assertOnly(self.compare())

    def test_severity_lowered_is_relaxed_raised_is_changed(self):
        sev = self.cand["erc"]["rule_severities"]
        sev["pin_not_connected"], sev["similar_labels"], sev["single_global_label"] = "warning", "ignore", "error"
        drc = self.cand["board"]["design_settings"]["rule_severities"]
        drc["clearance"], drc["hole_clearance"] = "ignore", "error"
        self.assertOnly(self.compare(), relaxed=[
            "ERC severity pin_not_connected: error -> warning", "ERC severity similar_labels: warning -> ignore",
            "DRC severity clearance: error -> ignore",
        ], changed=["ERC severity single_global_label: ignore -> error", "DRC severity hole_clearance: ignore -> error"])

    def test_severity_removed_compares_kicad_default(self):
        self.base["erc"]["rule_severities"]["similar_labels"] = "error"  # stricter than KiCad's default warning
        self.cand["erc"]["rule_severities"] = {"single_global_label": "ignore"}
        del self.cand["board"]["design_settings"]["rule_severities"]["hole_clearance"]  # ignore -> default error
        self.cand["board"]["design_settings"]["rule_severities"]["new_check"] = "ignore"
        self.assertOnly(self.compare(), relaxed=[  # pin_not_connected: error -> (absent) = default error: no change
            "ERC severity similar_labels: error -> (absent) (KiCad default warning)",
        ], changed=["DRC severity hole_clearance: ignore -> (absent) (KiCad default error)",
                    "DRC severity new_check: (absent) -> ignore"])

    def test_unreadable_severity_fails_closed(self):
        values = {"null": (None, "null"), "number": (0, "a number"), "boolean": (True, "a boolean"),
                  "array": (["ignore"], "an array"), "object": ({"x": 1}, "an object"),
                  "capitalised": ("Error", "'Error'"), "unknown": ("info", "'info'"), "empty": ("", "''")}
        sections = {"ERC": lambda p: p["erc"]["rule_severities"],
                    "DRC": lambda p: p["board"]["design_settings"]["rule_severities"]}
        for label, sev in sections.items():
            for side in ("cand", "base"):
                for name, (value, shown) in values.items():
                    with self.subTest(section=label, side=side, value=name):
                        self.base, self.cand = base_project(), base_project()
                        doc = getattr(self, side)
                        sev(doc)["aaa_first_key"] = value
                        sev(self.cand)["zzz_check"] = "ignore"  # what KiCad would read is unknown now
                        res = self.compare()
                        path = self.dir / f"{side}.kicad_pro"
                        self.assertEqual(res["errors"], [
                            f"cannot read rule file {path}: {label} severity aaa_first_key is {shown}, not "
                            '"error", "warning" or "ignore": KiCad cannot read it and stops reading '
                            "rule_severities there, so later severities keep their defaults"])
                        self.assertEqual(res["relaxed"], res["errors"])  # fails closed; no partial comparison
                        self.assertFalse([x for x in res["changed"] if f"{label} severity" in x], res["changed"])

    def test_reviewer_case_null_then_errors_lowered_fails_closed(self):
        # KiCad stops at the null: the explicit errors after it fall back to their (warning) defaults.
        drc = self.cand["board"]["design_settings"]["rule_severities"]
        drc.clear()
        drc.update({"annular_width": None, "silk_overlap": "error", "text_height": "error"})
        res = self.compare()
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("DRC severity annular_width is null", res["errors"][0])
        self.assertTrue(res["relaxed"])
        del self.cand["board"]["design_settings"]["rule_severities"]
        self.cand["board"]["design_settings"]["rule_severities"] = {"hole_near_hole": None}  # KiCad 8 key: read too
        self.assertIn("DRC severity hole_near_hole is null", self.compare()["errors"][0])

    def test_unknown_severity_removed_is_only_changed(self):
        self.base["erc"]["rule_severities"]["retired_check"] = "error"
        self.assertOnly(self.compare(), changed=["ERC severity retired_check: error -> (absent)"])

    def test_pin_map_lowered_once_per_pin_pair(self):
        pm = self.cand["erc"]["pin_map"]
        pm[1][1] = 1
        pm[3][1] = pm[1][3] = 0
        pm[2][2] = 2
        self.assertOnly(self.compare(), relaxed=[
            "ERC pin_map Output/Output [1][1]: error -> warning",
            "ERC pin_map Output/Tri-state [1][3]: warning -> ok",
        ], changed=["ERC pin_map Bidirectional/Bidirectional [2][2]: ok -> error"])

    def test_exclusions_added_relaxed_removed_or_reanchored_changed(self):
        ds = self.cand["board"]["design_settings"]
        ds["drc_exclusions"] = [[f"footprint_type_mismatch|150000000|109537500|{U1}|{Z}", "approved MX switch"],
                                [f"clearance|1|2|{U2}|{Z}", "agent waiver"]]
        self.cand["erc"]["erc_exclusions"] = [[f"pin_not_connected|10|20|{U2}|{Z}", ""]]
        self.assertOnly(self.compare(), relaxed=[
            f"ERC exclusion added: pin_not_connected|10|20|{U2}|{Z}",
            f"DRC exclusion added: clearance|1|2|{U2}|{Z} (agent waiver)",
        ], changed=[
            "DRC exclusion re-anchored (same rule and items, new position): "
            f"footprint_type_mismatch|146446875|109537500|{U1}|{Z} -> footprint_type_mismatch|150000000|109537500|{U1}|{Z}",
        ])

    def test_exclusion_removed_or_comment_edited_is_changed_plain_strings_supported(self):
        key = f"footprint_type_mismatch|146446875|109537500|{U1}|{Z}"
        self.cand["board"]["design_settings"]["drc_exclusions"] = [[key, "reworded"]]
        self.base["erc"]["erc_exclusions"] = [f"label_dangling|5|5|{U2}|{Z}"]  # older plain-string form
        self.cand["erc"]["erc_exclusions"] = []
        self.assertOnly(self.compare(), changed=[
            f"ERC exclusion removed: label_dangling|5|5|{U2}|{Z}",
            f"DRC exclusion comment changed: {key}: approved MX switch -> reworded",
        ])

    def test_exclusion_without_items_is_not_reanchored(self):
        self.base["board"]["design_settings"]["drc_exclusions"] = [[f"unconnected_items|1|1|{Z}|{Z}", ""]]
        self.cand["board"]["design_settings"]["drc_exclusions"] = [[f"unconnected_items|9|9|{Z}|{Z}", ""]]
        res = self.compare()
        self.assertEqual(res["relaxed"], [f"DRC exclusion added: unconnected_items|9|9|{Z}|{Z}"])
        self.assertEqual(res["changed"], [f"DRC exclusion removed: unconnected_items|1|1|{Z}|{Z}"])

    def test_board_min_rules(self):
        r = self.cand["board"]["design_settings"]["rules"]
        r["min_clearance"], r["min_resolved_spokes"], r["min_track_width"], r["max_error"] = 0.1, 1, 0.2, 0.01
        self.assertOnly(self.compare(), relaxed=[
            "DRC board rule min_clearance: 0.15 -> 0.1", "DRC board rule min_resolved_spokes: 2 -> 1",
        ], changed=["DRC board rule max_error: 0.005 -> 0.01", "DRC board rule min_track_width: 0.15 -> 0.2"])

    def test_net_classes(self):
        classes = self.cand["net_settings"]["classes"]
        classes[0]["clearance"], classes[0]["via_diameter"] = 0.1, 0.4  # Default
        del classes[1]  # Power removed
        classes.append({"name": "HV", "clearance": 1.0, "track_width": 0.5})
        self.assertOnly(self.compare(), relaxed=[
            "net class removed: Power", "net class Default clearance: 0.15 -> 0.1",
        ], changed=["net class added: HV", "net class Default via_diameter: 0.6 -> 0.4"])

    def test_net_class_track_width_decrease_relaxed_increase_changed(self):
        classes = self.cand["net_settings"]["classes"]
        classes[0]["track_width"], classes[1]["track_width"], classes[1]["clearance"] = 0.15, 0.6, 0.3
        self.assertOnly(self.compare(), relaxed=["net class Default track_width: 0.2 -> 0.15"],
                        changed=["net class Power clearance: 0.2 -> 0.3", "net class Power track_width: 0.5 -> 0.6"])

    def test_patterns_assignments_and_other_settings_are_changed(self):
        ns = self.cand["net_settings"]
        ns["netclass_patterns"] = [{"netclass": "Default", "pattern": "VBAT"}]
        ns["netclass_assignments"] = {"VBAT": "Default"}
        self.cand["board"]["design_settings"]["defaults"]["copper_text_size_h"] = 1.0
        self.cand["board"]["design_settings"]["track_widths"] = [0.0, 0.1]
        self.assertOnly(self.compare(), changed=[
            "board.design_settings.defaults.copper_text_size_h: 1.5 -> 1.0",
            "board.design_settings.track_widths: [0.0, 0.2] -> [0.0, 0.1]",
            'net class pattern added: {"netclass": "Default", "pattern": "VBAT"}',
            'net class pattern removed: {"netclass": "Power", "pattern": "VBAT"}',
            'net_settings.netclass_assignments: (absent) -> {"VBAT": "Default"}',
        ])

    def test_custom_rules_any_change_is_changed_missing_file_is_empty(self):
        rule = '(version 1)\n# keep HV apart\n(rule "hv"\n  (constraint clearance (min 1mm))\n  (condition "A.NetClass == \'HV\'"))\n'
        self.assertOnly(self.compare(base_dru=None, cand_dru=None))
        res = self.compare(base_dru=None, cand_dru=rule)
        self.assertEqual(res["relaxed"], [])
        self.assertEqual(res["changed"], [
            '.kicad_dru custom rule hv added: (rule "hv" (constraint clearance (min 1mm)) '
            "(condition \"A.NetClass == 'HV'\"))",
            ".kicad_dru version added: (version 1)"])
        reformatted = '(version 1)\n(rule "hv" (constraint clearance (min 1mm)) (condition "A.NetClass == \'HV\'"))'
        (self.dir / "base.kicad_dru").write_text(rule, encoding="utf-8")
        self.assertOnly(self.compare(cand_dru=reformatted))  # comments and layout only
        looser = reformatted.replace("1mm", "0.5mm")
        res = self.compare(cand_dru=looser)
        self.assertEqual(res["relaxed"], [])
        self.assertEqual(len(res["changed"]), 1)
        self.assertTrue(res["changed"][0].startswith(".kicad_dru custom rule hv modified: "))
        (self.dir / "cand.kicad_dru").unlink()
        res = self.compare()  # a custom rule only adds constraints: removing one is a relaxation
        self.assertEqual([x.split(":")[0] for x in res["relaxed"]], [".kicad_dru custom rule hv removed"])
        self.assertEqual([x.split(":")[0] for x in res["changed"]], [".kicad_dru version removed"])

    def test_missing_project_file_counts_as_empty(self):
        res = rule_relaxations(self.dir / "none.kicad_pro", None, self.dir / "none2.kicad_pro", None)
        self.assertEqual(res, {"relaxed": [], "changed": [], "errors": []})

    def test_board_rule_removed_null_or_not_a_number_compares_kicad_default(self):
        r = self.cand["board"]["design_settings"]["rules"]
        del r["min_track_width"]  # 0.15 -> KiCad default 0.2: tighter
        r["min_clearance"] = None  # 0.15 -> default 0.0
        r["min_resolved_spokes"] = "two"  # 2 -> default 2: no change
        self.base["board"]["design_settings"]["rules"]["min_hole_clearance"] = 0.3
        self.cand["board"]["design_settings"]["rules"]["min_hole_clearance"] = "0.3"  # not a number: default 0.25
        self.assertOnly(self.compare(), relaxed=[
            "DRC board rule min_clearance: 0.15 -> null (KiCad default 0.0)",
            "DRC board rule min_hole_clearance: 0.3 -> 0.3 (KiCad default 0.25)",
        ], changed=["DRC board rule min_track_width: 0.15 -> (absent) (KiCad default 0.2)"])

    def test_net_class_value_removed_falls_back_to_default_class(self):
        self.base["net_settings"]["classes"][1]["clearance"] = 0.3
        del self.cand["net_settings"]["classes"][1]["clearance"]  # Power 0.3 -> Default's 0.15
        self.cand["net_settings"]["classes"][1]["track_width"] = None  # Power 0.5 -> Default's 0.2
        self.assertOnly(self.compare(), relaxed=[
            "net class Power clearance: 0.3 -> (absent) (from Default class: 0.15)",
            "net class Power track_width: 0.5 -> null (from Default class: 0.2)"])
        self.cand["net_settings"]["classes"] = [c for c in self.cand["net_settings"]["classes"]
                                                if c["name"] != "Default"]  # Default -> KiCad's 0.2/0.2
        self.cand["net_settings"]["classes"][0].update(clearance=0.3, track_width=0.5)
        self.assertOnly(self.compare(), changed=[
            "net class Default clearance: 0.15 -> (absent) (KiCad default 0.2)",
            "net class Default via_diameter: 0.6 -> (absent)"])

    def test_meta_version_change_does_not_excuse_a_relaxation(self):
        self.base["meta"], self.cand["meta"] = {"version": 2}, {"version": 3}
        self.base["erc"]["rule_severities"]["similar_labels"] = "error"
        del self.cand["erc"]["rule_severities"]["similar_labels"]
        res = self.compare()
        self.assertEqual(res["relaxed"], ["ERC severity similar_labels: error -> (absent) (KiCad default warning)"])
        self.assertIn("project file format version (meta.version): 2 -> 3", res["changed"])

    def test_pattern_reorder_is_changed(self):
        ns = self.base["net_settings"]
        ns["netclass_patterns"] = [{"netclass": "Power", "pattern": "VBAT"}, {"netclass": "Default", "pattern": "V*"}]
        self.cand["net_settings"]["netclass_patterns"] = list(reversed(ns["netclass_patterns"]))
        res = self.compare()
        self.assertEqual(res["relaxed"], [])
        self.assertEqual(len(res["changed"]), 1)
        self.assertTrue(res["changed"][0].startswith("net class pattern order changed: "))

    def test_malformed_input_is_an_error_item_not_a_crash(self):
        cases = {
            "top level array": (b"[]", "top level is an array, expected an object"),
            "invalid UTF-8": (b'{"erc": "\xff"}', "not valid UTF-8"),
            "invalid JSON": (b'{"erc": ', "not valid JSON"),
            "erc a list": (json.dumps({"erc": []}).encode(), "erc is an array, expected an object"),
            "rules a string": (json.dumps({"board": {"design_settings": {"rules": "x"}}}).encode(),
                               "board.design_settings.rules is a string, expected an object"),
            "classes an object": (json.dumps({"net_settings": {"classes": {}}}).encode(),
                                  "net_settings.classes is an object, expected an array"),
            "class without name": (json.dumps({"net_settings": {"classes": [7]}}).encode(),
                                   "net_settings.classes[0] is not an object with a string name"),
        }
        for name, (raw, problem) in cases.items():
            with self.subTest(case=name):
                self.compare()  # writes base/cand .kicad_pro
                (self.dir / "cand.kicad_pro").write_bytes(raw)
                res = rule_relaxations(self.dir / "base.kicad_pro", None, self.dir / "cand.kicad_pro", None)
                expected = f"cannot read rule file {self.dir / 'cand.kicad_pro'}: {problem}"
                self.assertTrue(any(e.startswith(expected) for e in res["errors"]), res["errors"])
                self.assertEqual(res["relaxed"][:len(res["errors"])], res["errors"])  # fails closed
        for raw, problem in ((b"(rule \xff)", "not valid UTF-8"), (b'(rule "x" (condition "a")', "unbalanced"),
                             (b"(rule x))", "unbalanced")):
            with self.subTest(dru=raw):
                res = self.compare(cand_dru="")
                (self.dir / "cand.kicad_dru").write_bytes(raw)
                res = rule_relaxations(self.dir / "base.kicad_pro", None, self.dir / "cand.kicad_pro",
                                       self.dir / "cand.kicad_dru")
                self.assertTrue(res["errors"] and problem in res["errors"][0], res)

    def test_duplicate_rule_names_are_handled_in_linear_time(self):
        n = 40000
        dru = "(version 1)\n" + '(rule "x #3" (constraint clearance (min 1mm)))\n' + \
              '(rule "x" (constraint clearance (min 1mm)))\n' * n
        t0 = time.monotonic()
        res = self.compare(base_dru=dru, cand_dru=dru)
        self.assertLess(time.monotonic() - t0, 20)  # quadratic naming took minutes at this size
        self.assertOnly(res)
        res = self.compare(cand_dru=dru.replace('(rule "x" (constraint clearance (min 1mm)))\n', "", 1))
        self.assertEqual(res["relaxed"], [f'.kicad_dru custom rule x #{n + 1} removed: (rule "x" (constraint '
                                          'clearance (min 1mm)))'])


TEMPLATE = {  # KiCad 10's own new-project template (share/kicad/template/kicad.kicad_pro)
    "board": {"design_settings": {"defaults": {}, "diff_pair_dimensions": [], "drc_exclusions": [], "rules": {},
                                  "track_widths": [], "via_dimensions": []}},
    "boards": [], "libraries": {"pinned_footprint_libs": [], "pinned_symbol_libs": []},
    "meta": {"filename": "kicad.kicad_pro", "version": 1},
    "net_settings": {"classes": [], "meta": {"version": 0}},
    "pcbnew": {"page_layout_descr_file": ""}, "sheets": [], "text_variables": {},
}


def saved_defaults() -> dict:
    """What KiCad writes for a project that keeps every default (all values spelled out)."""
    d = KICAD10_DEFAULTS
    pro = copy.deepcopy(TEMPLATE)
    pro["meta"]["version"] = 3
    pro["erc"] = {"erc_exclusions": [], "meta": {"version": 0}, "pin_map": copy.deepcopy(d["erc_pin_map"]),
                  "rule_severities": dict(d["erc_severities"])}
    ds = pro["board"]["design_settings"]
    ds["rule_severities"], ds["rules"] = dict(d["drc_severities"]), dict(d["board_rules"])
    pro["net_settings"]["classes"] = [{"name": "Default", **d["default_netclass"], "via_diameter": 0.6}]
    return pro


class ImplicitDefaultsTest(Compare):
    """Minimal files (no erc section, rules {}) are compared through KiCad 10's defaults."""

    def setUp(self):
        super().setUp()
        self.base, self.cand = copy.deepcopy(TEMPLATE), copy.deepcopy(TEMPLATE)

    def test_each_relaxation_from_the_template_is_caught(self):
        zero = [[0] * 12 for _ in range(12)]
        cases = [
            (lambda p: p.setdefault("erc", {}).setdefault("rule_severities", {}).update(pin_not_connected="ignore"),
             ["ERC severity pin_not_connected: (absent) (KiCad default error) -> ignore"]),
            (lambda p: p["board"]["design_settings"].setdefault("rule_severities", {}).update(clearance="ignore"),
             ["DRC severity clearance: (absent) (KiCad default error) -> ignore"]),
            (lambda p: p["board"]["design_settings"]["rules"].update(min_track_width=0.1),
             ["DRC board rule min_track_width: (absent) (KiCad default 0.2) -> 0.1"]),
            (lambda p: p["net_settings"]["classes"].append({"name": "Default", "clearance": 0.1}),
             ["net class Default clearance: (absent) (KiCad default 0.2) -> 0.1"]),
        ]
        for mutate, relaxed in cases:
            with self.subTest(relaxed=relaxed):
                self.cand = copy.deepcopy(TEMPLATE)
                mutate(self.cand)
                self.assertEqual(self.compare()["relaxed"], relaxed)
        self.cand = copy.deepcopy(TEMPLATE)
        self.cand["erc"] = {"pin_map": zero}
        relaxed = self.compare()["relaxed"]
        self.assertIn("ERC pin_map Output/Output [1][1]: error -> ok", relaxed)
        self.assertIn("ERC pin_map Input/Unconnected [0][11]: error -> ok", relaxed)
        cells = {(i, j) for i, row in enumerate(KICAD10_DEFAULTS["erc_pin_map"]) for j, v in enumerate(row)
                 if v and j >= i}
        self.assertEqual(len(relaxed), len(cells))  # every non-ok default, each pin pair once

    def test_kicad_saved_full_defaults_are_not_a_relaxation(self):
        self.cand = saved_defaults()
        res = self.compare()
        self.assertEqual(res["relaxed"], [])
        self.assertFalse([x for x in res["changed"] if "severity" in x or "pin_map" in x or "board rule" in x
                          or "net class Default clearance" in x or "track_width" in x], res["changed"])
        self.base, self.cand = saved_defaults(), copy.deepcopy(TEMPLATE)  # and back to the minimal file
        self.assertEqual(self.compare()["relaxed"], [])

    def test_malformed_pin_map_falls_back_to_defaults(self):
        self.base = saved_defaults()
        self.base["erc"]["pin_map"][1][1] = 2
        self.cand = copy.deepcopy(self.base)
        self.cand["erc"]["pin_map"] = [[0] * 11 for _ in range(12)]  # KiCad ignores it: defaults apply
        res = self.compare()
        self.assertEqual(res["relaxed"], [])  # the defaults equal this base
        self.assertTrue(any("not a 12x12 map" in x for x in res["changed"]))
        self.base["erc"]["pin_map"][2][2] = 2  # stricter than the default: falling back loosens it
        self.base["erc"]["pin_map"][1][3] = self.base["erc"]["pin_map"][3][1] = 2
        res = self.compare()
        self.assertEqual(res["relaxed"], ["ERC pin_map Output/Tri-state [1][3]: error -> warning",
                                          "ERC pin_map Bidirectional/Bidirectional [2][2]: error -> ok"])

    def test_identical_is_clean(self):
        self.assertOnly(self.compare())


class RulesRefreshTest(unittest.TestCase):
    """C13 fail-first bundle: `kai rules refresh`, baseline loader, revert/forgery blocking, and interlocks."""

    DRU_RELAX = (
        '(version 1)\n'
        '(rule "qfn_fine_pitch"\n'
        '  (constraint clearance (min 0.1mm))\n'
        '  (condition "A.Reference == \'U1\' && B.Reference == \'U1\'"))\n'
    )

    def setUp(self):
        from kai import core, lifecycle, project, run as runmod
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.runs, self.archive = self.root / "runs", self.root / "archive"
        self.src_dir = self.root / "src" / "p"
        self.src_dir.mkdir(parents=True)
        self.pro_doc = base_project()
        (self.src_dir / "p.kicad_pro").write_text(json.dumps(self.pro_doc), encoding="utf-8")
        (self.src_dir / "p.kicad_sch").write_text("(kicad_sch)\n", encoding="utf-8")
        (self.src_dir / "p.kicad_pcb").write_text("work-board", encoding="utf-8")
        for patch in (
            mock.patch.object(project, "RUNS", self.runs),
            mock.patch.object(lifecycle, "RUNS", self.runs),
            mock.patch.object(runmod, "RUNS", self.runs),
            mock.patch.object(lifecycle, "ARCHIVE", self.archive),
            mock.patch.object(project, "tool_versions", lambda: {}),
            mock.patch.object(project, "source_git_state", lambda path: None),
            mock.patch.object(project, "_git_toplevel", lambda path: None),
            mock.patch.object(project, "file_formats", lambda *a, **k: {"kicad": None, "pcb": None, "sch": None}),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, None)

    def _start_run(self, name="r1") -> Path:
        from test_lifecycle import kai
        code, ctx, err = kai("start", self.src_dir / "p.kicad_pro", "--new", "--name", name, "--profile", "default")
        self.assertEqual(code, 0, err)
        return Path(ctx["run"])

    def _patch_final_and_gate(self, g):
        from kai import report
        from kai.schematic import erc_settings_fingerprint
        drc_ok = {"by_severity": {}, "by_type": {}, "excluded_by_type": {}, "unconnected_count": 0, "parity_count": 0,
                  "ignored_checks": [], "parity": []}

        def fake_erc(run, target="work", force=False):
            return {"by_severity": {}, "settings": erc_settings_fingerprint(run.project_files(target)["pro"])}

        for attr, fn in (
            ("run_erc", fake_erc),
            ("run_netlist", lambda *a, **k: None),
            ("_netlist_diff", lambda run: {"pins_changed": {}, "components_changed": {}, "procurement_changed": {}}),
            ("board_facts", lambda pcb, out: g.facts[Path(pcb).read_text(encoding="utf-8")]),
            ("run_drc", lambda *a, **k: dict(drc_ok)),
            ("integrity", lambda *a, **k: {"ok": True, "issues": []}),
            ("critical_set", lambda run: set()),
            ("compute_metrics", lambda *a, **k: {"totals": {}, "netclass_width_violations": [],
                                                 "width_semantics": "preferred-width/1",
                                                 "preferred_width_deviations": [], "per_net": {}}),
        ):
            p = mock.patch.object(report, attr, fn)
            p.start()
            self.addCleanup(p.stop)

    def test_scoped_dru_refresh_edit_apply_final_and_revert_blocking(self):
        from kai import edit
        from kai.run import Run
        from test_acceptance import GateStubs, facts, fp, viol
        from test_lifecycle import kai

        g = GateStubs(self)
        g.facts["work-board"] = facts(fps=[fp("f1", "U1")])
        g.facts["edited-board"] = facts(fps=[fp("f1", "U1")])
        self._patch_final_and_gate(g)
        run_dir = self._start_run()

        # 1. Agent placing the same scoped .kicad_dru relaxation in work/edit copy is refused.
        g.strict["rules-edit-original"] = [viol("clearance", "t-qfn", "p1")]
        edit.edit_prepare(Run(run_dir), "agent-relax")
        (run_dir / "scratch/edit/agent-relax/p/p.kicad_dru").write_text(self.DRU_RELAX, encoding="utf-8")
        (run_dir / "scratch/edit/agent-relax/p/p.kicad_pcb").write_text("edited-board", encoding="utf-8")
        code, _, _ = kai("edit", run_dir, "agent-relax", "--check")
        self.assertEqual(code, 0)
        code, _, err = kai("edit", run_dir, "agent-relax", "--apply", "--reason", "agent attempt")
        self.assertNotEqual(code, 0)
        self.assertIn("project rules relaxed", err)
        self.assertFalse((run_dir / "work/p/p.kicad_dru").exists())

        # 2. User edits source .kicad_dru and refreshes baseline; original/ and manifest stay untouched.
        orig_pro_before = (run_dir / "original/p/p.kicad_pro").read_bytes()
        manifest_before = (run_dir / "source-manifest.json").read_bytes()
        (self.src_dir / "p.kicad_dru").write_text(self.DRU_RELAX, encoding="utf-8")
        code, refreshed, err = kai("rules", "refresh", run_dir)
        self.assertEqual(code, 0, err)
        self.assertEqual(refreshed["schema"], "kai.rules-baseline/1")
        self.assertEqual((refreshed["seq"], refreshed["prev_seq"], refreshed["status"]), (1, 0, "applied"))
        self.assertIsNone(refreshed["files"]["dru"]["before_sha256"])
        self.assertEqual((run_dir / "work/p/p.kicad_dru").read_text(encoding="utf-8"), self.DRU_RELAX)
        self.assertEqual((run_dir / "original/p/p.kicad_pro").read_bytes(), orig_pro_before)
        self.assertFalse((run_dir / "original/p/p.kicad_dru").exists())
        self.assertEqual((run_dir / "source-manifest.json").read_bytes(), manifest_before)

        # Pre-refresh edit copy is now STALE and refused on --apply.
        code, _, err = kai("edit", run_dir, "agent-relax", "--apply", "--reason", "stale")
        self.assertNotEqual(code, 0)

        # 3. Edit copy relying on the refreshed .kicad_dru passes --apply, and final PASSES with audit notes.
        edit.edit_prepare(Run(run_dir), "qfn-ok")
        (run_dir / "scratch/edit/qfn-ok/p/p.kicad_pcb").write_text("edited-board", encoding="utf-8")
        code, _, err = kai("edit", run_dir, "qfn-ok", "--check")
        self.assertEqual(code, 0, err)
        code, _, err = kai("edit", run_dir, "qfn-ok", "--apply", "--reason", "qfn layout under refreshed dru")
        self.assertEqual(code, 0, err)
        code, final, err = kai("final", run_dir)
        self.assertEqual((code, final["verdict"]["status"]), (0, "PASS"), (final, err))
        self.assertTrue(final["source_acceptable"])
        self.assertEqual(kai("verify-source", run_dir)[1]["source_state"], "approved_changes")
        self.assertTrue(any("rules baseline" in n for n in final["verdict"]["notes"]), final["verdict"]["notes"])
        self.assertTrue(any("qfn_fine_pitch" in n for n in final["verdict"]["notes"]), final["verdict"]["notes"])
        code, _, err = kai("report", run_dir)
        self.assertEqual(code, 0, err)
        report_md = (run_dir / "reports/REPORT.md").read_text(encoding="utf-8")
        self.assertIn("qfn_fine_pitch", report_md)

        # 4. Agent attempting a further relaxation in work/edit copy is still refused.
        edit.edit_prepare(Run(run_dir), "further-relax")
        looser_pro = copy.deepcopy(self.pro_doc)
        looser_pro["board"]["design_settings"]["rules"]["min_clearance"] = 0.08
        (run_dir / "scratch/edit/further-relax/p/p.kicad_pro").write_text(json.dumps(looser_pro), encoding="utf-8")
        kai("edit", run_dir, "further-relax", "--check")
        code, _, err = kai("edit", run_dir, "further-relax", "--apply", "--reason", "agent relax")
        self.assertNotEqual(code, 0)
        self.assertIn("project rules relaxed", err)

        # 5. Reverting source .kicad_dru (removing it back to init state) makes final FAIL.
        (self.src_dir / "p.kicad_dru").unlink()
        code, final_rev, _ = kai("final", run_dir)
        self.assertEqual((code, final_rev["verdict"]["status"]), (1, "FAIL"))
        self.assertFalse(final_rev["source_acceptable"])
        self.assertEqual(kai("verify-source", run_dir)[1]["source_state"], "drift")
        # Re-check: editing another source file also fails final even when .kicad_dru matches refresh.
        (self.src_dir / "p.kicad_dru").write_text(self.DRU_RELAX, encoding="utf-8")
        (self.src_dir / "p.kicad_sch").write_text("(kicad_sch (edited))\n", encoding="utf-8")
        code, final_other, _ = kai("final", run_dir)
        self.assertEqual((code, final_other["verdict"]["status"]), (1, "FAIL"))
        self.assertFalse(final_other["source_acceptable"])

    def test_per_file_conflict_chaining_tampering_and_interlocks(self):
        from kai import core, dispatch, edit, history, job_schema, rules
        from kai.run import Run
        from test_acceptance import DRC_OK, EV_OK, GateStubs, OK_INTEGRITY, facts, fp
        from test_lifecycle import kai

        g = GateStubs(self)
        g.facts["work-board"] = facts(fps=[fp("f1", "U1")])
        g.facts["cand-board"] = facts(fps=[fp("f1", "U1")])
        self._patch_final_and_gate(g)
        run_dir = self._start_run("r2")

        # Record a pre-refresh accepted edit (accepted_count -> 1) and a pre-refresh Freerouting candidate.
        edit.edit_prepare(Run(run_dir), "pre1")
        (run_dir / "scratch/edit/pre1/p/p.kicad_pcb").write_text("cand-board", encoding="utf-8")
        kai("edit", run_dir, "pre1", "--check")
        code, _, err = kai("edit", run_dir, "pre1", "--apply", "--reason", "pre-refresh edit")
        self.assertEqual(code, 0, err)

        # Seed required schematic review evidence and record a hash-bound PASS schematic gate.
        from kai import export as exportmod
        core.write_json(run_dir / "reports" / "erc-work.json", {"by_severity": {}})
        core.write_json(run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        core.write_json(run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(run_dir)),
            "verified": 0, "quarantined": [],
        })
        code, _, err = kai("gate", run_dir, "--status", "PASS", "--reason", "verified")
        self.assertEqual(code, 0, err)

        # Create a pre-refresh Freerouting candidate mirroring work/ (without .kicad_dru).
        cid = "001-freerouting-old"
        cdir = run_dir / "candidates" / cid
        (cdir / "project/p").mkdir(parents=True)
        (cdir / "project/p/p.kicad_pcb").write_text("cand-board", encoding="utf-8")
        (cdir / "project/p/p.kicad_pro").write_text(json.dumps(self.pro_doc), encoding="utf-8")
        (cdir / "_route").mkdir()
        (cdir / "_route/base-facts.json").write_text(json.dumps(facts(fps=[fp("f1", "U1")])), encoding="utf-8")
        (cdir / "candidate.json").write_text(json.dumps({
            "id": cid, "engine": "freerouting", "route": {"ok": True}, "ripup_nets": [], "excluded_nets": [],
            "evaluation": {**copy.deepcopy(EV_OK), "totals": {}, "integrity": OK_INTEGRITY},
        }), encoding="utf-8")

        # Modify work .kicad_pro (non-relaxing) while source modifies ONLY .kicad_dru -> per-file check allows refresh!
        work_pro = copy.deepcopy(self.pro_doc)
        work_pro["text_variables"] = {"REV": "B"}
        (run_dir / "work/p/p.kicad_pro").write_text(json.dumps(work_pro), encoding="utf-8")
        (self.src_dir / "p.kicad_dru").write_text(self.DRU_RELAX, encoding="utf-8")
        code, r1, err = kai("rules", "refresh", run_dir)
        self.assertEqual(code, 0, err)
        self.assertEqual((r1["seq"], r1["accepted_count"]), (1, 1))
        self.assertEqual(json.loads((run_dir / "work/p/p.kicad_pro").read_text(encoding="utf-8"))["text_variables"],
                         {"REV": "B"})
        self.assertFalse(r1["gate"]["invalidated"])  # .kicad_dru refresh keeps PASS gate intact

        # Conflict: now source ALSO modifies .kicad_pro while work .kicad_pro differs from baseline -> refused with keys.
        src_pro_new = copy.deepcopy(self.pro_doc)
        src_pro_new["board"]["design_settings"]["rules"]["min_clearance"] = 0.1
        (self.src_dir / "p.kicad_pro").write_text(json.dumps(src_pro_new), encoding="utf-8")
        code, _, err = kai("rules", "refresh", run_dir)
        self.assertNotEqual(code, 0)
        self.assertIn("text_variables", err)
        # Restore source .kicad_pro, then conflict on .kicad_dru (both work and source changed it) -> refused.
        (self.src_dir / "p.kicad_pro").write_text(json.dumps(self.pro_doc), encoding="utf-8")
        (run_dir / "work/p/p.kicad_dru").write_text('(version 1)\n(rule "work_only" (constraint clearance (min 0.2mm)))\n',
                                                    encoding="utf-8")
        (self.src_dir / "p.kicad_dru").write_text('(version 1)\n(rule "src_v2" (constraint clearance (min 0.12mm)))\n',
                                                  encoding="utf-8")
        code, _, err = kai("rules", "refresh", run_dir)
        self.assertNotEqual(code, 0)
        self.assertIn("work_only", err)

        # Rollback across accepted_count barrier (snapshot 001 is before refresh) is refused.
        code, _, err = kai("rollback", run_dir)
        self.assertNotEqual(code, 0)
        self.assertIn("rules refresh", err)

        # Stale Freerouting candidate (project/ lacks refreshed .kicad_dru) is refused by accept until reevaluated.
        (run_dir / "work/p/p.kicad_dru").write_text(self.DRU_RELAX, encoding="utf-8")
        (self.src_dir / "p.kicad_dru").write_text(self.DRU_RELAX, encoding="utf-8")
        code, _, err = kai("accept", run_dir, cid, "--reason", "stale cand")
        self.assertNotEqual(code, 0)
        self.assertIn("reevaluate", err)
        from kai import routing
        with mock.patch.object(routing, "evaluate_candidate",
                               lambda *a, **k: {**copy.deepcopy(EV_OK), "totals": {}, "integrity": OK_INTEGRITY}):
            code, _, err = kai("reevaluate", run_dir, cid)
        self.assertEqual(code, 0, err)
        self.assertEqual((cdir / "project/p/p.kicad_dru").read_text(encoding="utf-8"), self.DRU_RELAX)
        code, _, err = kai("accept", run_dir, cid, "--reason", "reevaluated cand")
        self.assertEqual(code, 0, err)
        # Post-refresh rollback (position 2 >= barrier 1) is allowed, while rolling back to 001 is still refused.
        code, _, err = kai("rollback", run_dir, "--to", "001")
        self.assertNotEqual(code, 0)
        self.assertIn("rules refresh", err)
        code, _, err = kai("rollback", run_dir)
        self.assertEqual(code, 0, err)

        # Refresh #2: deleting source .kicad_dru removes work .kicad_dru and chains seq 2 -> prev_seq 1.
        (self.src_dir / "p.kicad_dru").unlink()
        code, r2, err = kai("rules", "refresh", run_dir)
        self.assertEqual(code, 0, err)
        self.assertEqual((r2["seq"], r2["prev_seq"]), (2, 1))
        self.assertIsNone(r2["files"]["dru"]["after_sha256"])
        self.assertIsNone(r2["files"]["dru"]["snapshot"])
        self.assertFalse((run_dir / "work/p/p.kicad_dru").exists())

        # Deleting source .kicad_pro is refused.
        pro_saved = (self.src_dir / "p.kicad_pro").read_bytes()
        (self.src_dir / "p.kicad_pro").unlink()
        code, _, err = kai("rules", "refresh", run_dir)
        self.assertNotEqual(code, 0)
        (self.src_dir / "p.kicad_pro").write_bytes(pro_saved)

        # Refresh #3: changing ERC settings in source .kicad_pro (when work matches baseline) invalidates PASS gate.
        (run_dir / "work/p/p.kicad_pro").write_bytes(pro_saved)
        erc_pro = copy.deepcopy(self.pro_doc)
        erc_pro["erc"]["rule_severities"]["pin_not_connected"] = "warning"
        (self.src_dir / "p.kicad_pro").write_text(json.dumps(erc_pro), encoding="utf-8")
        code, r3, err = kai("rules", "refresh", run_dir)
        self.assertEqual(code, 0, err)
        self.assertEqual(r3["seq"], 3)
        self.assertTrue(r3["gate"]["invalidated"])
        self.assertIn("INVALIDATED", r3["gate"]["notice"])

        # Reverting refreshed .kicad_pro back to its initial manifest hash must STILL fail final (no revert bypass).
        (self.src_dir / "p.kicad_pro").write_bytes(pro_saved)
        code, final_man_rev, _ = kai("final", run_dir)
        self.assertEqual((code, final_man_rev["verdict"]["status"]), (1, "FAIL"))
        self.assertFalse(final_man_rev["source_acceptable"])
        # Re-establish fresh review evidence, gate PASS, and live refreshed source, then verify post-refresh source-apply + final PASS.
        (self.src_dir / "p.kicad_pro").write_text(json.dumps(erc_pro), encoding="utf-8")
        (run_dir / "work/p/p.kicad_sch").write_text("(kicad_sch (updated))\n", encoding="utf-8")
        code_stale, _, _ = kai("gate", run_dir, "--status", "PASS", "--reason", "stale")
        self.assertEqual(code_stale, 2)
        core.write_json(run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(run_dir)),
            "verified": 0, "quarantined": [],
        })
        code, _, err = kai("gate", run_dir, "--status", "PASS", "--reason", "re-verified after ERC refresh")
        self.assertEqual(code, 0, err)
        code, final_ok, err = kai("final", run_dir)
        self.assertEqual((code, final_ok["verdict"]["status"]), (0, "PASS"), (final_ok, err))
        if os.name == "nt":
            code, applied, err = kai("source-apply", run_dir, "p/p.kicad_sch",
                                     "--approval", "Apply reviewed schematic after rules refresh")
            self.assertEqual((code, applied["status"]), (0, "applied"), (applied, err))
            code, final_after_apply, err = kai("final", run_dir)
            self.assertEqual((code, final_after_apply["verdict"]["status"]), (0, "PASS"), (final_after_apply, err))

        # Tampering a snapshot in rules-baseline/ fails closed.
        snap = run_dir / "rules-baseline/003/p.kicad_pro"
        snap_bytes = snap.read_bytes()
        snap.chmod(0o644)
        snap.write_bytes(b"{}")
        with self.assertRaises(rules.RuleBaselineError):
            rules.load_rules_baseline(Run(run_dir))
        snap.write_bytes(snap_bytes)
        snap.chmod(0o444)

        # Close archives rules-baseline/ under records/rules-baseline/ with verified hashes.
        code, closed, err = kai("close", run_dir, "--status", "done")
        self.assertEqual((code, closed["closed"]), (0, True), err)
        arch = Path(closed["archive"])
        self.assertTrue((arch / "records/rules-baseline/003/record.json").is_file())
        self.assertNotIn("rules-baseline", closed["not_archived"])

        self.assertFalse(any("rule" in op for op in dispatch.ACTIONS))
        self.assertFalse(any("rule" in op for op in job_schema.PARAMETERS))
        lib_dir = self.root / "src" / "Lib"
        lib_dir.mkdir()
        (lib_dir / "a.kicad_sym").write_text('(kicad_symbol_lib (version 20241209) (symbol "A"))\n', encoding="utf-8")
        from kai import library as libmod
        with mock.patch.object(libmod, "installed_formats", return_value={}):
            code, lctx, err = kai("start", lib_dir, "--new", "--name", "lib1", "--profile", "default")
        self.assertEqual(code, 0, err)
        code, _, err = kai("rules", "refresh", lctx["run"])
        self.assertNotEqual(code, 0)
        self.assertIn("library run", err)

    def test_a_changed_rule_file_is_unverifiable_only_when_a_damaged_record_names_it(self):
        from kai import core
        from test_lifecycle import kai
        run_dir = self._start_run("r-drift")
        dru, sch = self.src_dir / "p.kicad_dru", self.src_dir / "p.kicad_sch"
        dru.write_text(self.DRU_RELAX, encoding="utf-8")
        self.assertEqual(kai("rules", "refresh", run_dir)[0], 0)
        record = run_dir / "scratch/source-apply/killed/record.json"

        def check(named, state, rules=None, sheet=None):
            """source_state with these files in the record of a killed source apply (None: a cut record)."""
            files = [{"rel": f"p/{n}", "destination": str(self.src_dir / n), "state": "planned"} for n in named or ()]
            core.write_json(record, {"schema": "kai-source-apply-v1", "status": "backed-up", "files": files})
            if named is None:
                record.write_text("{", encoding="utf-8")
            saved = dru.read_bytes(), sch.read_bytes()
            if rules is None:
                dru.unlink()
            else:
                dru.write_text(rules, encoding="utf-8")
            if sheet:
                sch.write_text(sheet, encoding="utf-8")
            out = kai("verify-source", run_dir)[1]
            dru.write_bytes(saved[0])
            sch.write_bytes(saved[1])
            self.assertEqual((out["source_state"], out["source_acceptable"]), (state, state == "approved_changes"),
                             out["unapproved_source_changes"])
            self.assertEqual(str(sch) in out["unapproved_source_changes"], bool(sheet))
            self.assertEqual(any("rules refresh" in c for c in out["unapproved_source_changes"]),
                             rules != self.DRU_RELAX)
        other, edited = "(version 1)", "(kicad_sch (edited))"
        check(["p.kicad_pcb"], "approved_changes", self.DRU_RELAX)
        check(["p.kicad_pcb"], "drift", self.DRU_RELAX, edited)
        for rules in (None, other):
            for sheet in (None, edited):
                with self.subTest(rules=rules, sheet=sheet):
                    check(["p.kicad_pcb"], "drift", rules, sheet)
        for named in (["p.kicad_dru"], None):
            with self.subTest(named=named):
                check(named, "unverifiable", other)
                check(named, "drift")  # no source apply removes a file
        check(["p.kicad_dru"], "drift", other, edited)
        check(["p.kicad_dru", "p.kicad_sch"], "unverifiable", other, edited)

    def test_rule_effect_skip_and_final_verdict_name_active_rules_baseline(self):
        from kai import report
        from test_acceptance import GateStubs, facts, fp
        from test_lifecycle import kai

        g = GateStubs(self)
        g.facts["work-board"] = facts(fps=[fp("f1", "U1")])
        self._patch_final_and_gate(g)
        run_dir = self._start_run("r-skip")

        # Without a rules baseline, skip wording refers to the original's rule files and clearance settings.
        code, final0, err = kai("final", run_dir)
        self.assertEqual((code, final0["verdict"]["status"]), (0, "PASS"), (final0, err))
        self.assertEqual(
            final0["rule_effect_vs_original"]["skipped"],
            "the rule files and the board's clearance settings are identical to the original's",
        )

        # After `kai rules refresh`, skip wording names the active rules baseline (with seq) instead of original.
        (self.src_dir / "p.kicad_dru").write_text(self.DRU_RELAX, encoding="utf-8")
        code, refreshed, err = kai("rules", "refresh", run_dir)
        self.assertEqual((code, refreshed["seq"]), (0, 1), err)
        code, final1, err = kai("final", run_dir)
        self.assertEqual((code, final1["verdict"]["status"]), (0, "PASS"), (final1, err))
        self.assertEqual(
            final1["rule_effect_vs_original"]["skipped"],
            "the rule files are identical to rules baseline 001 and the board's clearance settings are identical to the original's",
        )

        # final_verdict reasons/notes also reference the active rules baseline when present.
        verdict = report.final_verdict({
            "source_acceptable": True,
            "erc_work": {"by_severity": {}},
            "rules_baseline": {"seq": 1, "cumulative_vs_original": {"relaxed": [], "changed": []}},
            "rule_changes_vs_original": {
                "relaxed": ["DRC board rule min_clearance: 0.15 -> 0.1"],
                "changed": ["DRC board rule min_track_width: 0.15 -> 0.2"],
                "errors": [],
            },
            "rule_effect_vs_original": {"relaxed": ["rule change hides hole_clearance ×1"]},
        })
        self.assertEqual(verdict["status"], "FAIL")
        self.assertIn("rule relaxed vs rules baseline 001: DRC board rule min_clearance: 0.15 -> 0.1", verdict["reasons"])
        self.assertIn(
            "rule change hides hole_clearance ×1 on the work board (vs rules baseline 001 and the original's clearance settings)",
            verdict["reasons"],
        )
        self.assertIn(
            "rule changed vs rules baseline 001 (for review, not a relaxation): DRC board rule min_track_width: 0.15 -> 0.2",
            verdict["notes"],
        )


class IgnoringRulesTest(unittest.TestCase):
    def test_only_rules_that_ignore_are_listed_with_their_constraints(self):
        with tempfile.TemporaryDirectory() as t:
            dru = Path(t, "p.kicad_dru")
            self.assertEqual(rules.ignoring_rules(dru), [])
            dru.write_text('(version 1)\n'
                           '(rule "says (severity ignore)" (constraint clearance (min 1mm)) (severity error))\n'
                           '(rule quiet ( constraint edge_clearance (min 0.1mm)) (constraint hole_clearance)\n'
                           '  (severity   ignore) (condition "A.Type == \'Pad\'"))\n'
                           '# (rule "off" (constraint clearance) (severity ignore))\n', encoding="utf-8")
            self.assertEqual(rules.ignoring_rules(dru), ["quiet: edge_clearance, hole_clearance"])
            dru.write_text("(rule quiet (severity ignore)", encoding="utf-8")
            (got,) = rules.ignoring_rules(dru)
            self.assertIn("cannot read rule file", got)


if __name__ == "__main__":
    unittest.main()
