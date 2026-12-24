"""kai.route-jobs/1 and kai.route-policy/1 (kailib.pcb_route_spec) on tiny invented boards; no KiCad.

Board: footprints U1 (pads 1 SIG, 2 GND), U2 (pad 1 SIG and two pads numbered 2) and two footprints named U3;
SIG segment 0x40, locked SIG segment 0x41, GND segment 0x42, SIG via 0x60; nets also DP and DM; layers F.Cu,
In1.Cu, B.Cu. Netclass of SIG: track 0.2 mm, via 0.6 / 0.3 mm.
"""
import copy
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import pcb_route_spec as spec  # noqa: E402
from kai.pcb_contract import ContractError  # noqa: E402
from kai.pcb_route import load_jobs  # noqa: E402

HASHES = {"board": "a" * 64, "project": "b" * 64, "rules": None}
NETCLASSES = {"SIG": {"track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3},
              "GND": {"track_width": 0.3, "via_diameter": None, "via_drill": None}}
LAYERS = ["F.Cu", "In1.Cu", "B.Cu"]


def uid(n):
    return f"00000000-0000-0000-0000-{n:012x}"


def square(x, y, r=0.2):
    return [{"outer": [[x - r, y - r], [x + r, y - r], [x + r, y + r], [x - r, y + r]], "holes": []}]


def geometry():
    def pad(n, fp, number, net, x):
        return {"id": uid(n), "footprint": uid(fp), "number": number, "net": net, "pos": [x, 1],
                "layers": ["F.Cu"], "copper": {"F.Cu": square(x, 1)}}

    def track(n, net, locked=False):
        return {"id": uid(n), "net": net, "layer": "F.Cu", "kind": "segment", "start": [0, 5], "end": [1, 5],
                "width": 0.2, "locked": locked}
    return {"layers": list(LAYERS), "nets": ["", "SIG", "GND", "DP", "DM"],
            "footprints": [{"id": uid(1), "ref": "U1"}, {"id": uid(2), "ref": "U2"}, {"id": uid(3), "ref": "U3"},
                           {"id": uid(4), "ref": "U3"}],
            "pads": [pad(0x11, 1, "1", "SIG", 1), pad(0x12, 1, "2", "GND", 2), pad(0x21, 2, "1", "SIG", 5),
                     pad(0x22, 2, "2", "GND", 6), pad(0x23, 2, "2", "GND", 7)],
            "tracks": [track(0x40, "SIG"), track(0x41, "SIG", locked=True), track(0x42, "GND")],
            "vias": [{"id": uid(0x60), "net": "SIG", "pos": [3, 3], "layers": list(LAYERS), "locked": False,
                      "copper": {l: square(3, 3) for l in LAYERS}}],
            "zones": []}


def policy(**changes):
    value = copy.deepcopy(spec.EMPTY_POLICY)
    value.update(changes)
    return value


def group(id="usb", nets=("DP", "DM"), references=("GND",)):
    return {"id": id, "nets": list(nets), "reference_nets": list(references)}


def job(**changes):
    value = {"id": "j1", "net": "SIG", "start": {"pad": {"ref": "U1", "number": "1"}},
             "goal": {"item": uid(0x21)}, "region": [0, 0, 8, 6], "grid": {"pitch": 0.025}, "layers": ["F.Cu"]}
    value.update(changes)
    return value


def document(*jobs, effective=None):
    effective = effective or spec.effective_policy({}, None)
    return {"schema": spec.JOBS_SCHEMA, "units": "mm", "input_hashes": dict(HASHES),
            "policy_sha256": spec.policy_sha256(effective), "jobs": list(jobs) or [job()]}


def resolve(doc, effective=None, geom=None):
    return spec.resolve(doc, geometry=geom or geometry(), effective=effective or spec.effective_policy({}, None),
                        input_hashes=dict(HASHES), netclasses=NETCLASSES)


class JobFormTest(unittest.TestCase):
    def test_v2_orders_are_at_most_two_complete_job_permutations(self):
        doc = document(job(), job(id="j2"))
        doc.update(schema="kai.route-jobs/2", orders=[["j2", "j1"], ["j1", "j2"]])
        self.assertIs(spec.validate_jobs(doc), doc)
        bound = resolve(doc)
        self.assertEqual((bound["schema"], bound["orders"]), (doc["schema"], doc["orders"]))
        for orders in ([], [["j1"]], [["j1", "j1"]], [["j1", "unknown"]],
                       [["j1", "j2"]] * 3):
            with self.subTest(orders=orders), self.assertRaises(ContractError):
                spec.validate_jobs(dict(doc, orders=orders))
        with self.assertRaises(ContractError):
            spec.validate_jobs(dict(doc, schema="kai.route-jobs/1"))

    def refused(self, doc, path):
        with self.assertRaises(ContractError) as caught:
            spec.validate_jobs(doc)
        self.assertEqual(caught.exception.path, path)

    def test_a_complete_job_file_is_valid_as_written(self):
        doc = document(job(width=0.25, via={"layers": ["F.Cu", "B.Cu"], "max": 2},
                           keepouts=[{"layers": ["F.Cu"], "polygon": square(2, 2)[0], "vias": True}],
                           costs={"via": 2, "bend_90": None, "layers": {"B.Cu": 0.5},
                                  "areas": [{"layers": ["F.Cu"], "polygon": square(3, 3)[0], "per_mm": 1}]},
                           remove=[uid(0x40)]))
        doc["sensitive"] = [group()]
        self.assertIs(spec.validate_jobs(doc), doc)

    def test_unknown_fields_bad_numbers_and_duplicates_are_refused(self):
        cases = [
            (dict(document(), extra=1), "/extra"),
            (document(job(colour="red")), "/jobs/0/colour"),
            (document(job(start={"pad": {"ref": "U1", "number": "1"}, "angle": 3})), "/jobs/0/start/angle"),
            (document(job(), job()), "/jobs/1/id"),
            (document(job(width=math.inf)), "/jobs/0/width"),
            (document(job(width=0)), "/jobs/0/width"),
            (document(job(grid={"pitch": 0.0255555})), "/jobs/0/grid/pitch"),
            (document(job(region=[8, 0, 0, 6])), "/jobs/0/region"),
            (document(job(layers=["F.SilkS"])), "/jobs/0/layers/0"),
            (document(job(start={"pad": {"ref": "U1", "number": "1"}, "item": uid(0x11)})), "/jobs/0/start"),
            (document(job(costs={"via": -1})), "/jobs/0/costs/via"),
            (document(job(costs={"areas": [{"layers": ["F.Cu"], "polygon": square(1, 1)[0], "per_mm": -2}]})),
             "/jobs/0/costs/areas/0/per_mm"),
            (document(job(via={"layers": ["F.Cu", "B.Cu"], "max": 0})), "/jobs/0/via/max"),
            (document(job(start={"item": uid(0x11), "exit": ["UP"]})), "/jobs/0/start/exit/0"),
            (document(job(remove=[uid(0x40), uid(0x40).upper()])), "/jobs/0/remove/1"),
            (dict(document(), units="mil"), "/units"),
            (dict(document(), schema="kai.route-jobs/3"), "/schema"),
            (dict(document(), sensitive=[group(nets=[])]), "/sensitive/0/nets"),
            (dict(document(), sensitive=[{"id": "usb", "nets": ["DP"]}]), "/sensitive/0/reference_nets"),
            (dict(document(), sensitive=[group(references=["DM"])]), "/sensitive/0/reference_nets/0"),
            (dict(document(), sensitive=[group(), group(nets=["SIG"])]), "/sensitive/1/id"),
        ]
        for doc, path in cases:
            with self.subTest(path=path):
                self.refused(doc, path)

    def test_job_files_are_read_strictly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs.json"
            text = json.dumps(document())
            for bad, where in ((text[:-1] + ', "units": "mm"}', ""), (text.replace('0.025', 'NaN'), "")):
                path.write_text(bad, encoding="utf-8")
                with self.subTest(text=bad[-30:]), self.assertRaises(ContractError) as caught:
                    load_jobs(path)
                self.assertEqual(caught.exception.path, where)
            path.write_text(text, encoding="utf-8")
            self.assertEqual(load_jobs(path), document())


class ResolveTest(unittest.TestCase):
    def refused(self, doc, path, effective=None):
        with self.assertRaises(ContractError) as caught:
            resolve(doc, effective)
        self.assertEqual(caught.exception.path, path)
        return caught.exception

    def test_selectors_become_exact_uuids_and_every_default_is_explicit(self):
        out = resolve(document(job(via={"layers": ["F.Cu", "B.Cu"], "max": 1}, layers=["F.Cu", "B.Cu"])))
        resolved = out["jobs"][0]
        self.assertEqual(resolved["start"], {"item": uid(0x11), "exit": list(spec.DIRECTIONS)})
        self.assertEqual(resolved["goal"], {"item": uid(0x21), "exit": list(spec.DIRECTIONS)})
        self.assertEqual(resolved["grid"], {"pitch": 0.025, "origin": [0, 0]})
        self.assertEqual(resolved["width"], 0.2)  # SIG's netclass track width
        self.assertEqual(resolved["via"], {"diameter": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"], "max": 1})
        self.assertEqual(resolved["costs"], spec.DEFAULT_COSTS)
        self.assertEqual((resolved["keepouts"], resolved["remove"], out["sensitive"]), ([], [], []))
        self.assertEqual(out["input_hashes"], HASHES)
        spec.validate_jobs(out)  # the resolved file is itself a valid job file
        self.assertEqual(resolve(out), out)  # and resolves to itself

    def test_stale_board_project_rules_and_policy_hashes_are_refused(self):
        for role in ("board", "project", "rules"):
            doc = document()
            doc["input_hashes"][role] = "c" * 64
            with self.subTest(role=role):
                self.refused(doc, "/input_hashes/" + role)
        styled = spec.effective_policy({}, {"angle": 90})
        self.assertNotEqual(spec.policy_sha256(styled), document()["policy_sha256"])
        self.refused(document(), "/policy_sha256", effective=styled)
        tightened = spec.effective_policy({"routing": policy(via_in_pad=True)}, None)
        self.refused(document(), "/policy_sha256", effective=tightened)

    def test_ambiguous_unknown_and_foreign_endpoints_are_refused(self):
        cases = [
            (job(start={"pad": {"ref": "U3", "number": "1"}}), "/jobs/0/start/pad/ref"),
            (job(start={"pad": {"ref": "U9", "number": "1"}}), "/jobs/0/start/pad/ref"),
            (job(goal={"pad": {"ref": "U2", "number": "2"}}), "/jobs/0/goal/pad/number"),
            (job(goal={"item": uid(0x12)}), "/jobs/0/goal"),          # a GND pad
            (job(goal={"item": uid(0x99)}), "/jobs/0/goal"),          # no such item
            (job(goal={"item": uid(0x11)}), "/jobs/0/goal"),          # the start itself
            (job(goal={"item": uid(0x60)}, layers=["B.Cu"]), "/jobs/0/start"),  # U1.1 has no B.Cu copper
            (job(net="NOPE"), "/jobs/0/net"),
            (job(layers=["In2.Cu"]), "/jobs/0/layers/0"),
            (job(layers=["B.Cu", "F.Cu"]), "/jobs/0/layers"),
        ]
        for value, path in cases:
            with self.subTest(path=path, job=value):
                self.refused(document(value), path)

    def test_only_listed_unlocked_tracks_and_vias_of_the_job_net_are_removable(self):
        self.assertEqual(resolve(document(job(remove=[uid(0x40), uid(0x60)])))["jobs"][0]["remove"],
                         [uid(0x40), uid(0x60)])
        for removal, why in ((uid(0x41), "locked"), (uid(0x42), "net"), (uid(0x12), "track or via")):
            with self.subTest(why=why):
                self.assertIn(why, self.refused(document(job(remove=[removal])), "/jobs/0/remove/0").reason)
        self.refused(document(job(goal={"item": uid(0x40)}, remove=[uid(0x40)])), "/jobs/0/goal")

    def test_jobs_may_tighten_the_policy_but_never_weaken_it(self):
        effective = spec.effective_policy({"routing": policy(sensitive=[group()])}, None)
        tightened = document(job(costs={"bend_45": None, "bend_135": None}), effective=effective)
        self.assertEqual(resolve(tightened, effective)["jobs"][0]["costs"]["bend_45"], None)
        self.refused(document(job(costs={"bend_135": 0.1}), effective=effective), "/jobs/0/costs/bend_135", effective)

    def test_a_job_file_adds_sensitive_groups_and_never_redefines_misnames_or_exempts_one(self):
        effective = spec.effective_policy({"routing": policy(sensitive=[group()])}, None)
        doc = dict(document(effective=effective), sensitive=[group("dp", ["DP"]), group("sig", ["SIG"], [])])
        out = resolve(doc, effective)
        self.assertEqual(out["sensitive"], doc["sensitive"])
        self.assertEqual(spec.sensitive_groups(effective, out), [group(), group("dp", ["DP"]),
                                                                 group("sig", ["SIG"], [])])
        # the policy's usb group cannot be narrowed by declaring it again, with fewer nets
        self.refused(dict(doc, sensitive=[group("usb", ["DP"])]), "/sensitive/0/id", effective)
        self.refused(dict(doc, sensitive=[group("rf", ["RF_FEED"])]), "/sensitive/0/nets/0", effective)
        # a job file may exempt only the policy's reference nets (GND), never another net
        self.refused(dict(doc, sensitive=[group("dp", ["DP"], ["SIG"])]), "/sensitive/0/reference_nets/0",
                     effective)
        for bad, path in ((group(nets=["DP", "D-"]), "/policy/sensitive/0/nets/1"),
                          (group(references=["GND", "AGND"]), "/policy/sensitive/0/reference_nets/1")):
            misnamed = spec.effective_policy({"routing": policy(sensitive=[bad])}, None)
            with self.subTest(path=path):
                self.refused(document(effective=misnamed), path, misnamed)


class PolicyTest(unittest.TestCase):
    def refused(self, value, path):
        with self.assertRaises(ContractError) as caught:
            spec.validate_policy(value)
        self.assertEqual(caught.exception.path, path)

    def test_the_empty_policy_is_the_default_and_the_style_angle_is_bound(self):
        self.assertEqual(spec.effective_policy({}, None), {"policy": spec.EMPTY_POLICY, "style_angle": None})
        self.assertEqual(spec.effective_policy({"routing": policy()}, None), spec.effective_policy(None, None))
        hashes = {spec.policy_sha256(spec.effective_policy({}, style)) for style in (None, {"angle": 45},
                                                                                     {"angle": 90})}
        self.assertEqual(len(hashes), 3)

    def test_inconsistent_policies_are_refused(self):
        cases = [
            (policy(extra=1), "/policy/extra"),
            (policy(sensitive=[group(nets=[])]), "/policy/sensitive/0/nets"),
            (policy(sensitive=[group(nets=["DP", "DP"])]), "/policy/sensitive/0/nets"),
            (policy(sensitive=[group(references=["DP"])]), "/policy/sensitive/0/reference_nets/0"),
            (policy(sensitive=[group(references=["GND", "GND"])]), "/policy/sensitive/0/reference_nets"),
            (policy(sensitive=[group(), group(nets=["SIG"])]), "/policy/sensitive/1/id"),
            (policy(costs=dict(spec.DEFAULT_COSTS, bend_90=-1)), "/policy/costs/bend_90"),
            (policy(keepouts=[{"id": "k", "layers": ["F.Cu"], "polygon": square(1, 1)[0], "vias": "yes"}]),
             "/policy/keepouts/0/vias"),
        ]
        for value, path in cases:
            with self.subTest(path=path):
                self.refused(value, path)


if __name__ == "__main__":
    unittest.main()
