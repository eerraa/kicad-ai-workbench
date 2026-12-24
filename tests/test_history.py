"""Unit tests for kailib.history: drc_regressions and _net_cost (rollback is covered in test_edit.py; no KiCad needed)."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from kai import history  # noqa: E402

BASE = {"drc": {"by_severity": {"error": 1, "warning": 3}, "by_type": {"error:clearance": 1, "warning:silk": 3},
                "unconnected_count": 2, "parity_count": 0},
        "netclass_width_violations": 0}


class DrcRegressionsTest(unittest.TestCase):
    def cand(self, **drc):
        c = copy.deepcopy(BASE)
        c["drc"].update(drc)
        return c

    def test_equal_or_better_is_not_a_regression(self):
        self.assertEqual(history.drc_regressions(BASE, copy.deepcopy(BASE)), [])
        better = self.cand(unconnected_count=0, by_severity={"warning": 9}, by_type={"warning:silk": 9})
        better["netclass_width_violations"] = 0
        self.assertEqual(history.drc_regressions(BASE, better), [])
        legacy = self.cand()
        legacy["netclass_width_violations"] = 1
        self.assertEqual(history.drc_regressions(legacy, copy.deepcopy(legacy)), [
            "legacy netclass width evaluation requires reevaluation; not proof of a hard-rule violation"])
        preferred = self.cand()
        preferred.update(width_semantics="preferred-width/1", preferred_width_deviations=2)
        self.assertEqual(history.drc_regressions(BASE, preferred), [])

    def test_each_regression_is_reported(self):
        c = self.cand(unconnected_count=3, by_severity={"error": 2}, by_type={"error:clearance": 1,
                                                                             "error:track_width": 1},
                      parity_count=1)
        c["netclass_width_violations"] = 2
        self.assertEqual(history.drc_regressions(BASE, c), [
            "unconnected 2 -> 3", "DRC errors 1 -> 2", "DRC error types increased: ['error:track_width']",
            "schematic parity regressed",
            "legacy netclass width evaluation requires reevaluation; not proof of a hard-rule violation"])

    def test_new_error_type_with_same_error_count(self):
        c = self.cand(by_type={"error:track_width": 1})
        self.assertEqual(history.drc_regressions(BASE, c), ["DRC error types increased: ['error:track_width']"])

    def test_none_counts_are_zero(self):
        b = self.cand(unconnected_count=None, parity_count=None)
        b["netclass_width_violations"] = None
        self.assertEqual(history.drc_regressions(b, self.cand(unconnected_count=0, parity_count=0)), [])
        self.assertEqual(history.drc_regressions(b, self.cand(unconnected_count=1)), ["unconnected None -> 1"])
        self.assertEqual(history.drc_regressions(b, copy.deepcopy(b)), [])


class NetCostTest(unittest.TestCase):
    METRICS = {"per_net": {"A": {"length": 1.23456, "vias": 2}, "B": {"length": 2.0, "vias": 1},
                           "C": {"length": 50.0, "vias": 9}, "D": {"segments": 0}}}

    def test_sums_only_requested_nets_with_via_penalty(self):
        self.assertEqual(history._net_cost(self.METRICS, {"A", "B"}, 0.5),
                         {"length": 3.235, "vias": 3, "cost": 4.735})

    def test_via_weight_scales_cost_only(self):
        self.assertEqual(history._net_cost(self.METRICS, {"A", "B"}, 2.0),
                         {"length": 3.235, "vias": 3, "cost": 9.235})

    def test_missing_nets_and_fields_cost_nothing(self):
        self.assertEqual(history._net_cost(self.METRICS, {"D", "UNROUTED"}, 1.0),
                         {"length": 0.0, "vias": 0, "cost": 0.0})
        self.assertEqual(history._net_cost(self.METRICS, set(), 1.0), {"length": 0, "vias": 0, "cost": 0})


if __name__ == "__main__":
    unittest.main()
