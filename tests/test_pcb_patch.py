"""Declarative PCB patches: UUID replay, conservative rebase and synthetic KiCad integration."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, pcb_build, pcb_snapshot
from kai.pcb_contract import ContractError, result_envelope, validate_delta
from test_pcb_build import (KICAD, TempRuns, NEW_SEGMENT, NEW_VIA, R3, R3_PAD1,
                           geometry, uid)


def snapshot(geom):
    """Synthetic extraction evidence, not evidence for any real board."""
    return result_envelope(
        schema_version="kai.pcb-geometry/1", model_version="kai.pcb-snapshot/1",
        tool_version="snapshot; kicad_ops sha256=" + "a" * 64
                     + "; pcb_geometry_ops sha256=" + "b" * 64,
        input_hashes=geom["provenance"]["input_hashes"], parameters={},
        elapsed_s=0, data=geom)


def saved_geometry():
    geom = geometry()
    geom["provenance"].update(tolerance=0.005, fill_mode="saved")
    for zone in geom["zones"]:
        zone["fills"]["refilled"] = None
    return geom


class PatchTest(unittest.TestCase):
    def setUp(self):
        from kai import pcb_patch
        self.patch = pcb_patch
        self.base = saved_geometry()
        self.new = copy.deepcopy(self.base)
        self.new["tracks"][0]["net"] = "GND"
        self.new["provenance"]["input_hashes"]["board"] = "c" * 64

    def export(self, base=None, new=None):
        result = self.patch.export_delta(snapshot(base or self.base), snapshot(new or self.new))
        self.assertTrue(result["ok"], result["errors"])
        return result["data"]["delta"]

    def test_export_is_declarative_and_preserves_addition_identity(self):
        addition = copy.deepcopy(self.base["tracks"][0])
        addition["id"] = uid(90)
        self.new["tracks"].append(addition)
        spec = self.export()
        self.assertNotIn("operations", spec)
        validate_delta(spec, self.base)
        plan = self.patch.compile_delta(spec, self.base)
        self.assertEqual([x for x in plan.addition_ids if x], [uid(90)])
        self.assertEqual(self.base["tracks"][0]["net"], "SIG")

    def test_rebase_keeps_unrelated_edits_and_already_applied_is_noop(self):
        spec = self.export()
        onto = copy.deepcopy(self.base)
        onto["tracks"][1]["net"] = "GND"
        onto["provenance"]["input_hashes"]["board"] = "d" * 64
        result = self.patch.rebase_delta(spec, snapshot(onto))
        self.assertTrue(result["ok"], result["errors"])
        rebased = result["data"]["delta"]
        self.assertEqual(rebased["after"]["tracks"][1]["net"], "GND")
        self.assertEqual(rebased["input_hashes"]["board"], "d" * 64)
        done = self.patch.rebase_delta(spec, snapshot(self.new))
        self.assertTrue(done["ok"], done["errors"])
        self.assertEqual(self.patch.compile_delta(done["data"]["delta"], self.new).delta["operations"], [])

    def test_an_added_arc_keeps_its_midpoint_and_uuid(self):
        self.new["tracks"].append(dict(self.new["tracks"][1], id=uid(91)))
        spec = self.export()
        compiled = self.patch.compile_delta(spec, self.base)
        i = compiled.addition_ids.index(uid(91))
        self.assertEqual((compiled.delta["operations"][i]["op"], compiled.delta["operations"][i]["item"]["mid"]),
                         ("add_segment", self.new["tracks"][1]["mid"]))

    def test_full_preimage_conflict_is_not_a_property_merge(self):
        onto = copy.deepcopy(self.base)
        onto["tracks"][0]["locked"] = True
        result = self.patch.rebase_delta(self.export(), snapshot(onto))
        self.assertFalse(result["ok"])
        self.assertIsNone(result["data"])
        self.assertEqual(result["partial"]["conflicts"][0]["id"], uid(4))
        self.assertNotIn("delta", result["partial"])

    def test_addition_collision_across_kinds_is_a_conflict(self):
        self.new["tracks"].append(dict(self.new["tracks"][0], id=uid(90)))
        spec = self.export()
        onto = copy.deepcopy(self.base)
        onto["vias"].append(dict(onto["vias"][0], id=uid(90)))
        result = self.patch.rebase_delta(spec, snapshot(onto))
        self.assertFalse(result["ok"])
        self.assertEqual(result["partial"]["conflicts"][0]["id"], uid(90))

    def test_schema_equivalence_does_not_round_or_match_coordinates(self):
        other = copy.deepcopy(self.base)
        other["outline"][0]["outer"] = list(reversed(other["outline"][0]["outer"]))
        other["outline"][0]["outer"].append(other["outline"][0]["outer"][0])
        other["tracks"].reverse()
        for item in other["footprints"] + other["pads"]:
            item["id"] = item["id"].upper()
            if "footprint" in item:
                item["footprint"] = item["footprint"].upper()
        result = self.patch.rebase_delta(self.export(), snapshot(other))
        self.assertTrue(result["ok"], result["errors"])
        other["tracks"][1]["start"][0] += 0.000001
        other["tracks"][1]["length"] = ((3 - 0.000001) ** 2 + 4 ** 2) ** 0.5
        self.assertFalse(self.patch.rebase_delta(self.export(), snapshot(other))["ok"])

    def test_unsupported_changes_and_missing_evidence_are_refused(self):
        for change in ("lock", "group", "fill", "frame", "net_delete"):
            new = copy.deepcopy(self.base)
            if change == "lock":
                new["tracks"][0]["locked"] = True
            elif change == "group":
                new["tracks"][0]["group"] = uid(92)
            elif change == "fill":
                new["zones"][0]["fills"]["saved"] = {}
            elif change == "frame":
                new["frame"]["origin"] = [1, 0]
            else:
                new["nets"].remove("")
            with self.subTest(change=change):
                result = self.patch.export_delta(snapshot(self.base), snapshot(new))
                self.assertFalse(result["ok"])
                self.assertIsNone(result["data"])
        self.assertFalse(self.patch.export_delta(self.base, self.new)["ok"])
        evidence = snapshot(self.new)
        evidence["tool_version"] = "unknown"
        self.assertFalse(self.patch.export_delta(snapshot(self.base), evidence)["ok"])

    def test_hashes_do_not_replace_content_preconditions_or_gate_code_revisions(self):
        spec = self.export()
        current = copy.deepcopy(self.base)
        current["tracks"][0]["locked"] = True
        with self.assertRaises(ContractError):
            self.patch.compile_delta(spec, current)
        spec["evidence"]["validator_sha256"] = "e" * 64
        spec["evidence"]["normalizer_sha256"] = "f" * 64
        self.patch.compile_delta(spec, self.base)

    def test_project_and_rules_changes_cannot_disappear_during_export_or_replay(self):
        for key in ("project", "rules"):
            with self.subTest(stage="export", key=key):
                changed = copy.deepcopy(self.base)
                changed["provenance"]["input_hashes"][key] = "e" * 64
                result = self.patch.export_delta(snapshot(self.base), snapshot(changed))
                self.assertFalse(result["ok"])
                self.assertIsNone(result["data"])
        spec = self.export()
        replay = copy.deepcopy(self.new)
        replay["provenance"]["input_hashes"]["board"] = "e" * 64
        self.patch.verify_replay(spec, self.base, replay)
        for key in ("project", "rules"):
            with self.subTest(stage="replay", key=key):
                changed = copy.deepcopy(replay)
                changed["provenance"]["input_hashes"][key] = "e" * 64
                with self.assertRaises(ContractError):
                    self.patch.verify_replay(spec, self.base, changed)

    def test_snapshot_contents_and_versions_must_match_recorded_evidence(self):
        spec = self.export()
        onto = copy.deepcopy(self.base)
        onto["tracks"][1]["net"] = "GND"
        onto["provenance"]["input_hashes"]["board"] = "d" * 64
        result = self.patch.rebase_delta(spec, snapshot(onto))
        self.assertTrue(result["ok"], result["errors"])
        rebased = result["data"]["delta"]
        for original in (spec, rebased):
            for change in ("postimage", "version"):
                with self.subTest(rebased=original is rebased, change=change):
                    changed = copy.deepcopy(original)
                    if change == "postimage":
                        changed["after"]["tracks"][0]["net"] = "SIG"
                    else:
                        for source in changed["evidence"]["sources"]:
                            source["provenance"]["kicad_version"] = "9.0"
                    with self.assertRaises(ContractError):
                        self.patch.compile_delta(changed, original["before"])

    def test_owner_closure_rejects_target_child_changes(self):
        self.new = copy.deepcopy(self.base)
        self.new["pads"][0]["net"] = "SIG"
        spec = self.export()
        onto = copy.deepcopy(self.base)
        onto["footprints"][0]["locked"] = True
        result = self.patch.rebase_delta(spec, snapshot(onto))
        self.assertFalse(result["ok"])
        self.assertEqual(result["partial"]["conflicts"][0]["id"], uid(1))
        onto = copy.deepcopy(self.base)
        onto["pads"].append(dict(onto["pads"][0], id=uid(93)))
        result = self.patch.rebase_delta(spec, snapshot(onto))
        self.assertFalse(result["ok"])
        self.assertEqual(result["partial"]["conflicts"][0]["id"], uid(1))

    def test_publication_and_cooperative_budgets(self):
        from kai.pcb_query import Budgets
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = self.patch.export_delta(snapshot(self.base), snapshot(self.new), out_dir=root)
            self.assertTrue(result["ok"], result["errors"])
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["delta.json", "operations"])
            receipts = list((root / "operations").glob("*/operation.json"))
            self.assertEqual(len(receipts), 1)
            receipt = core.read_json(receipts[0])
            self.assertEqual(receipt["terminal"]["outcome"], "completed")
            publication = next(stage for stage in receipt["stages"] if stage["name"] == "publication")
            artifact = next(item for item in publication["artifacts"] if item["path"] == "delta.json")
            self.assertEqual(artifact["sha256"], core.sha256_file(root / "delta.json"))
            self.assertEqual(result["data"]["files"][0]["name"], "delta.json")
            blocked = self.patch.export_delta(root / "delta.json", snapshot(self.new),
                                              budgets=Budgets(max_input_bytes=1))
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked["errors"][0]["path"], "/budgets")
        timeout = self.patch.export_delta(snapshot(self.base), snapshot(self.new),
                                         budgets=Budgets(timeout_s=1e-12))
        self.assertEqual(timeout["completeness"], "timed_out")


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class PatchBuildTest(TempRuns, unittest.TestCase):
    def test_export_rebase_build_preserves_ids_moves_and_unrelated_target(self):
        from kai import pcb_patch
        run = self.make_run()
        work = run.project_files()["pcb"]
        original = work.read_bytes()
        base = pcb_snapshot.snapshot(run).result
        self.assertTrue(base["ok"], base["errors"])
        ops = [{"op": "remove", "id": uid(0x103)},
               {"op": "remove", "id": uid(0x106)},
               {"op": "track_net", "id": uid(0x105), "net": "GND"},
               {"op": "placement", "id": R3, "value": [31, 16, 30, "B"]},
               {"op": "add_segment", "item": NEW_SEGMENT},
               {"op": "add_via", "item": NEW_VIA}]
        authored = pcb_build.build(run, "authored", self.bound(run, ops))
        new = pcb_snapshot.snapshot(run, "edit:authored").result
        with tempfile.TemporaryDirectory() as folder:
            exported = pcb_patch.export_delta(base, new, out_dir=Path(folder))
            self.assertTrue(exported["ok"], exported["errors"])
            spec = pcb_build.load_delta(Path(folder) / "delta.json")
            self.assertEqual(spec, exported["data"]["delta"])
        expected_ids = set(authored.result["data"]["generated_ids"])
        target = pcb_build.build(run, "target", self.bound(
            run, [{"op": "track_net", "id": uid(0x104), "net": "GND"},
                  {"op": "add_segment", "item": dict(
                      NEW_SEGMENT, net="B", start=[2, 15], end=[3, 15])}]))
        onto = pcb_snapshot.snapshot(run, "edit:target").result
        rebased = pcb_patch.rebase_delta(spec, onto)
        self.assertTrue(rebased["ok"], rebased["errors"])
        built = pcb_build.build(run, "target", rebased["data"]["delta"], continue_edit=True)
        self.assertEqual(set(built.result["data"]["generated_ids"]), expected_ids)
        after = pcb_snapshot.snapshot(run, "edit:target").result
        self.assertTrue(after["ok"], after["errors"])
        objects = {i["id"]: i for kind in pcb_build.KINDS for i in after["data"].get(kind, [])}
        self.assertTrue(expected_ids <= objects.keys())
        self.assertTrue(set(target.result["data"]["generated_ids"]) <= objects.keys())
        self.assertEqual(objects[uid(0x104)]["net"], "GND")
        self.assertEqual(objects[uid(0x105)]["net"], "GND")
        self.assertNotIn(uid(0x103), objects)
        self.assertNotIn(uid(0x106), objects)
        self.assertEqual(objects[R3]["pos"], [31, 16])
        self.assertEqual(objects[R3]["side"], "B")
        self.assertIn(R3_PAD1, objects)
        self.assertEqual(work.read_bytes(), original)
        self.assertIn("acceptance", built.edit_report)


if __name__ == "__main__":
    unittest.main()
