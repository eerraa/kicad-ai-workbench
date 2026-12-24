"""DRC report diff on tiny synthetic KiCad 10 reports; expected values are hand-derived."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai.pcb_drc_diff import DIAGNOSTIC, drc_diff


def uid(n):
    return f"00000000-0000-0000-0000-{n:012x}"


def entry(type_, severity, ids, *, description="d", pos=(1.0, 2.0), excluded=False, comment=None):
    v = {"type": type_, "severity": severity, "description": description,
         "items": [{"uuid": uid(i), "description": f"item {i}", "pos": {"x": pos[0], "y": pos[1]}} for i in ids]}
    if excluded:
        v.update(excluded=True, comment=comment or "")
    return v


def report(violations=(), unconnected=(), parity=(), *, version="10.0.7",
           included=("error", "warning", "exclusion"), ignored=()):
    return {"$schema": "https://schemas.kicad.org/drc.v1.json", "coordinate_units": "mm",
            "date": "2026-01-01T00:00:00", "kicad_version": version, "source": "synthetic.kicad_pcb",
            "included_severities": list(included),
            "ignored_checks": [{"key": k, "description": k} for k in ignored],
            "violations": [copy.deepcopy(v) for v in violations],
            "unconnected_items": [copy.deepcopy(v) for v in unconnected],
            "schematic_parity": [copy.deepcopy(v) for v in parity]}


def rows(result):
    return {(r["category"], r["status"], r["severity"], r["type"]): (r["base"], r["new"], r["delta"])
            for r in result["data"]["counts"]}


class DrcDiff(unittest.TestCase):
    def test_expired_budget_is_not_success(self):
        from kai.pcb_query import Budgets
        with mock.patch("kai.pcb_query.time.perf_counter", side_effect=[0, 2, 2]):
            result = drc_diff(report(), report(), budgets=Budgets(timeout_s=1))
        self.assertEqual((result["ok"], result["completeness"], result["data"]), (False, "timed_out", None))

    def test_self_diff_has_no_differences(self):
        r = report([entry("clearance", "error", (1, 2)), entry("via_dangling", "warning", (3,))],
                   [entry("unconnected_items", "error", (4, 5))], [entry("missing_footprint", "warning", (6,))])
        result = drc_diff(r, copy.deepcopy(r))
        self.assertTrue(result["ok"])
        data = result["data"]
        self.assertEqual((data["added"], data["removed"], data["reclassified"], data["matched"]), ([], [], [], 4))
        self.assertTrue(all(d == 0 for _, _, d in rows(result).values()))
        self.assertEqual(data["authority"], "diagnostic")
        self.assertIn(DIAGNOSTIC, result["warnings"])

    def test_description_position_and_item_order_are_presentation_only(self):
        base = report([entry("clearance", "error", (1, 2), description="a", pos=(1, 1))])
        new = report([entry("clearance", "error", (2, 1), description="localised b", pos=(9, 9))])
        data = drc_diff(base, new)["data"]
        self.assertEqual((data["added"], data["removed"], data["matched"]), ([], [], 1))

    def test_identity_is_type_severity_and_item_uuids(self):
        base = report([entry("clearance", "error", (1, 2)), entry("track_dangling", "warning", (7,))])
        new = report([entry("clearance", "error", (1, 3)), entry("track_dangling", "error", (7,))])
        data = drc_diff(base, new)["data"]
        self.assertEqual(sorted((e["type"], e["severity"], tuple(e["item_uuids"])) for e in data["removed"]),
                         [("clearance", "error", (uid(1), uid(2))), ("track_dangling", "warning", (uid(7),))])
        self.assertEqual(sorted((e["type"], e["severity"], tuple(e["item_uuids"])) for e in data["added"]),
                         [("clearance", "error", (uid(1), uid(3))), ("track_dangling", "error", (uid(7),))])
        self.assertEqual(data["reclassified"], [{
            "category": "violations", "type": "track_dangling", "item_uuids": [uid(7)],
            "before": {"status": "active", "severity": "warning"}, "after": {"status": "active", "severity": "error"}}])
        self.assertEqual(data["removed"][0]["items"][0]["description"], "item 1")  # presentation kept

    def test_excluded_violations_are_separate(self):
        base = report([entry("courtyards_overlap", "error", (1, 2), excluded=True, comment="approved")])
        new = report([entry("courtyards_overlap", "error", (1, 2))])
        data = drc_diff(base, new)["data"]
        self.assertEqual([(e["status"], e.get("comment")) for e in data["removed"]], [("excluded", "approved")])
        self.assertEqual([e["status"] for e in data["added"]], ["active"])
        self.assertEqual(data["reclassified"][0]["before"]["status"], "excluded")
        self.assertEqual(data["totals"]["violations"], {"active": {"base": 0, "new": 1, "delta": 1},
                                                        "excluded": {"base": 1, "new": 0, "delta": -1}})
        self.assertTrue(data["excluded_reported"])

    def test_unconnected_items_and_counts(self):
        base = report([entry("clearance", "error", (1, 2)), entry("clearance", "error", (3, 4)),
                       entry("via_dangling", "warning", (5,))],
                      [entry("unconnected_items", "error", (10, 11)), entry("unconnected_items", "error", (12, 13))])
        new = report([entry("clearance", "error", (1, 2)), entry("track_dangling", "warning", (6,))],
                     [entry("unconnected_items", "error", (10, 11))])
        result = drc_diff(base, new)
        self.assertEqual(rows(result), {
            ("violations", "active", "error", "clearance"): (2, 1, -1),
            ("violations", "active", "warning", "track_dangling"): (0, 1, 1),
            ("violations", "active", "warning", "via_dangling"): (1, 0, -1),
            ("unconnected_items", "active", "error", "unconnected_items"): (2, 1, -1)})
        removed = [(e["category"], tuple(e["item_uuids"])) for e in result["data"]["removed"]]
        self.assertIn(("unconnected_items", (uid(12), uid(13))), removed)
        self.assertEqual(len(removed), 3)
        self.assertEqual(result["data"]["matched"], 2)

    def test_repeated_identities_match_as_often_as_they_occur(self):
        v = entry("hole_to_hole", "error", (1, 2))
        data = drc_diff(report([v, v]), report([v, v, v]))["data"]
        self.assertEqual((len(data["added"]), data["removed"], data["matched"]), (1, [], 2))

    def test_ignored_checks_difference_warns(self):
        result = drc_diff(report(ignored=("silk_overlap",)), report(ignored=("silk_overlap", "hole_clearance")))
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["ignored_checks"]["added"], ["hole_clearance"])
        self.assertTrue(any("ignored checks differ" in w for w in result["warnings"]))

    def test_path_input_hash(self):
        r = report([entry("clearance", "error", (1, 2))])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "drc.json"
            path.write_text(json.dumps(r), encoding="utf-8")
            result = drc_diff(path, r)
            self.assertEqual(result["input_hashes"]["base_report"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(result["data"]["matched"], 1)

    def test_unsupported_or_incomparable_reports_refused(self):
        no_uuid = report([entry("clearance", "error", (1,))])
        del no_uuid["violations"][0]["items"][0]["uuid"]
        bad_schema = report()
        bad_schema["$schema"] = "https://schemas.kicad.org/erc.v1.json"
        cases = [
            (report(), report(version="9.0.1"), "error", "/new_report/kicad_version"),
            (report(version="10.0.6"), report(), "error", "/new_report/kicad_version"),
            (report(), report(included=("error", "warning")), "error", "/new_report/included_severities"),
            (no_uuid, report(), "incomplete", "/base_report/violations/0/items/0/uuid"),
            (bad_schema, report(), "error", "/base_report/$schema"),
            (report([{"type": "clearance", "severity": "fatal", "items": []}]), report(), "error",
             "/base_report/violations/0/severity"),
        ]
        self._refused(cases)

    def test_contradictory_severity_metadata_refused(self):
        # Fix 5: severity metadata must use KiCad 10 names and agree with the report's entries.
        self._refused([
            (report(included=("not-a-severity",)), report(included=("not-a-severity",)), "error",
             "/base_report/included_severities"),
            (report([entry("clearance", "warning", (1, 2))], included=("error", "exclusion")),
             report(included=("error", "exclusion")), "error", "/base_report/violations/0/severity"),
            (report(unconnected=[entry("unconnected_items", "error", (1, 2))], included=("warning",)),
             report(included=("warning",)), "error", "/base_report/unconnected_items/0/severity"),
            (report([entry("clearance", "error", (1, 2), excluded=True)], included=("error", "warning")),
             report(included=("error", "warning")), "error", "/base_report/violations/0/excluded"),
            (report([entry("clearance", "info", (1, 2))]), report(), "error", "/base_report/violations/0/severity"),
        ])

    def _refused(self, cases):
        for base, new, completeness, path in cases:
            result = drc_diff(base, new)
            self.assertEqual((result["ok"], result["completeness"], result["data"]), (False, completeness, None))
            self.assertEqual(result["errors"][0]["path"], path)


if __name__ == "__main__":
    unittest.main()
