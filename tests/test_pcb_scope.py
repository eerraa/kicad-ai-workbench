"""Scope completion contracts on hand-derived synthetic copper, never real boards."""
import argparse
import copy
import json
import math
from pathlib import Path
import unittest

from test_pcb_cli import TempRun, kai_pcb, write
from test_pcb_connectivity import J1, board, uid
from test_pcb_query import rect, seg, zone
from kai import pcb
from kai.pcb_contract import ContractError
from kai.pcb_motion import _Motion, _unexplained
from kai.pcb_diff import diff
from kai.pcb_scope import scope


def spec(g):
    return {"schema": "kai.pcb-scope/1", "input_hashes": copy.deepcopy(g["provenance"]["input_hashes"]),
            "connections": [{"id": "local", "net": "P",
                             "pads": [{"ref": "J1", "number": n} for n in ("1", "2", "3")]}],
            "immutable": [uid(0x300)], "exclusions": ["Remote modules and matrix"]}


def data(result):
    return result["data"] or result["partial"]


def moved(g, dx=0.0, dy=0.0, turn=0.0, flip=False, pads=(100, 101, 112)):
    """A copy with J1 placed elsewhere, carrying the listed pads: KiCad's flip (mirror in y), turn, then move."""
    n = copy.deepcopy(g)
    a = math.radians(turn)

    def at(p):
        x, y = p[0], -p[1] if flip else p[1]
        return [round(x * math.cos(a) + y * math.sin(a) + dx, 6), round(-x * math.sin(a) + y * math.cos(a) + dy, 6)]

    def layer(name):
        return name.translate(str.maketrans("FB", "BF")) if flip else name

    def shapes(layers):
        return {layer(name): [{"outer": [at(p) for p in poly["outer"]],
                               "holes": [[at(p) for p in h] for h in poly["holes"]]} for poly in polygons]
                for name, polygons in layers.items()}
    fp = n["footprints"][0]
    fp.update(pos=at(fp["pos"]), rotation=turn, side="B" if flip else "F",
              courtyards=shapes(fp["courtyards"]))
    text = fp["reference_text"]
    text.update(pos=at(text["pos"]), rotation=turn, layer=layer(text["layer"][0]) + ".SilkS")
    keep = {uid(p) for p in pads}
    n["pads"] = [p for p in n["pads"] if p["id"] in keep]
    for p in n["pads"]:
        p.update(pos=at(p["pos"]), rotation=turn, copper=shapes(p["copper"]),
                 copper_by_fill={k: shapes(v) for k, v in p["copper_by_fill"].items()})
        p["layers"] = list(p["copper"])
        if p["drill"]:
            p["drill"].update(pos=at(p["drill"]["pos"]), rotation=turn)
    return n


def recopper(item, polygons):
    """Give every layer of a pad or via the same new polygons."""
    copper = {layer: polygons for layer in item["layers"]}
    item.update(copper=copper, copper_by_fill={"saved": copper, "refilled": copper})


MOVES = {"translate": {"dx": 3.0, "dy": -1.5}, "quarter": {"dx": 1.0, "turn": 90.0},
         "oblique": {"dy": 2.0, "turn": 33.3}, "flip": {"dx": 20.0, "dy": 5.0, "turn": 180.0, "flip": True}}


class LocalChange(unittest.TestCase):
    def finding(self, g, n, target):
        r = scope(g, n, {**spec(g), "immutable": [target]})
        found = data(r)["immutable"]
        self.assertEqual((found["state"], found["findings"][0]["status"]), ("changed", "changed"))
        self.assertNotEqual(data(r)["summary"]["overall"], "complete")
        return found["findings"][0], found["moved_footprints"]

    def test_a_carried_item_is_a_rigid_move_and_still_changed(self):
        for name, move in MOVES.items():
            g = board()
            n = moved(g, **move)
            for target in (J1, uid(100), uid(101), uid(112)):
                with self.subTest(move=name, target=target):
                    entry, footprints = self.finding(g, n, target)
                    local = entry["local"]
                    self.assertEqual((local["classification"], local["frame"], local["fields"], local["aspects"]),
                                     ("rigid_move", "footprint", [], []))
                    self.assertEqual(local["motion"], {"dx_mm": move.get("dx", 0.0), "dy_mm": move.get("dy", 0.0),
                                                       "rotation_deg": move.get("turn", 0.0),
                                                       "flipped": move.get("flip", False)})
                    self.assertEqual([(f["id"], f["ref"], f["items"]) for f in footprints], [(J1, "J1", [target])])
                    self.assertIn("position", entry["aspects"])

    def test_a_real_change_is_named_whatever_the_move(self):
        for name, move in MOVES.items():
            g = board()
            for change, fields, aspects in (("size", ["copper"], ["shape"]), ("net", ["net"], ["net"]),
                                            ("drill", ["drill"], ["drill"]),
                                            ("shift", ["copper", "drill", "pos"], ["drill", "position", "shape"])):
                n = moved(g, **move)
                p = next(p for p in n["pads"] if p["id"] == uid(100))
                if change == "size":
                    x, y = p["pos"]
                    recopper(p, [rect(x - 0.6, y - 0.6, x + 0.6, y + 0.6)])
                elif change == "net":
                    p["net"] = "Q"
                elif change == "drill":
                    p["drill"]["size"] = [0.5, 0.5]
                else:  # the whole pad: its copper is not where the footprint carries it either
                    p["pos"][0] += 0.01
                    p["drill"]["pos"][0] += 0.01
                    recopper(p, [{"outer": [[x + 0.01, y] for x, y in poly["outer"]], "holes": []}
                                 for poly in p["copper"]["F.Cu"]])
                with self.subTest(move=name, change=change):
                    entry, _ = self.finding(g, n, uid(100))
                    self.assertEqual((entry["local"]["classification"], entry["local"]["fields"],
                                      entry["local"]["aspects"]), ("changed_after_alignment", fields, aspects))
                    if move.get("flip"):
                        self.assertLessEqual(set(aspects), set(entry["aspects"]))

    def test_a_flipped_and_resized_single_layer_pad_reads_shape(self):
        g = board()
        n = moved(g, **MOVES["flip"])
        self.assertNotIn("shape", self.finding(g, n, uid(101))[0]["aspects"])
        p = next(p for p in n["pads"] if p["id"] == uid(101))
        x, y = p["pos"]
        recopper(p, [rect(x - 0.7, y - 0.5, x + 0.7, y + 0.5)])
        entry, _ = self.finding(g, n, uid(101))
        self.assertEqual(entry["local"]["aspects"], ["shape"])
        self.assertIn("shape", entry["aspects"])

    def test_a_nanometre_shift_inside_a_still_footprint_is_no_move(self):
        g, n = board(), board()
        n["pads"][1]["pos"][0] += 1e-6
        entry, footprints = self.finding(g, n, uid(101))
        self.assertEqual((entry["local"]["fields"], footprints), (["pos"], []))

    def test_without_a_common_owner_the_local_change_is_unknown(self):
        g, n = board(), moved(board(), dx=1.0)
        other = copy.deepcopy(n["footprints"][0])
        other.update(id=uid(0x301), ref="J2")
        n["footprints"].append(other)
        n["pads"][1]["footprint"] = other["id"]
        entry, footprints = self.finding(g, n, uid(101))
        self.assertEqual(entry["local"], {"classification": "unknown", "frame": None, "motion": None,
                                          "fields": None, "aspects": None})
        self.assertEqual(footprints, [])

    def test_board_items_translate_in_their_own_frame(self):
        def via(n):
            v = n["vias"][0]
            v["pos"] = [46, 10]
            recopper(v, [rect(45.7, 9.7, 46.3, 10.3, holes=[[[45.85, 9.85], [46.15, 9.85], [46.15, 10.15],
                                                              [45.85, 10.15]]])])

        def small_via(n):
            via(n)
            n["vias"][0]["diameter"] = 0.5

        def track(n, end=(16, 11)):
            n["tracks"][0].update(seg(200, end, (11, 11), "P"))  # also reversed

        def longer_track(n):
            track(n, (17, 11))

        def outline(n, *box):
            n["zones"][0]["outline"] = [rect(*box)]
        for change, target, fields, dx in (
                (via, 400, [], 1.0), (small_via, 400, ["diameter"], 1.0), (track, 200, [], 1.0),
                (longer_track, 200, ["end"], None), (lambda n: outline(n, 51, -1, 67, 11), 500, [], 2.0),
                (lambda n: n["zones"][0].update(net="Q", outline=[rect(49, -1, 65, 11.0005)]), 500, ["net"], 0.0),
                (lambda n: outline(n, 49, -1, 66, 11), 500, None, None)):
            g, n = board(), board()
            change(n)
            with self.subTest(target=target, fields=fields):
                local = self.finding(g, n, uid(target))[0]["local"]
                self.assertEqual(local["fields"], fields)
                self.assertEqual(local["classification"], "unknown" if fields is None else
                                 "changed_after_alignment" if fields else "rigid_move")
                self.assertEqual(local["motion"] and local["motion"]["dx_mm"], dx)

    def test_turns_compose_from_any_start_and_in_a_flip(self):
        def turned(turn, flip=False):  # KiCad stores the footprint's turn to 4 decimals
            n = moved(board(), turn=turn, flip=flip)
            n["footprints"][0]["rotation"] = round(turn, 4)
            return n
        for name, before, after, angle in (
                ("turn", (30.0,), (75.0,), 45.0), ("flip", (30.0,), (90.0, True), 120.0),
                ("flip back", (90.0, True), (30.0,), 120.0), ("rounded", (10.00004999,), (55.00005001,), 45.0001)):
            g, n = turned(*before), turned(*after)
            for target in (J1, uid(100), uid(101), uid(112)):
                with self.subTest(turn=name, target=target):
                    local = self.finding(g, n, target)[0]["local"]
                    self.assertEqual((local["classification"], local["motion"]["rotation_deg"]), ("rigid_move", angle))

    def test_a_layer_gained_is_no_shape_change(self):
        for name, move in {"still": {}, **MOVES}.items():
            g = board()
            n = moved(g, **move)
            p = next(p for p in n["pads"] if p["id"] == uid(101))
            polygons, p["layers"] = next(iter(p["copper"].values())), ["F.Cu", "B.Cu"]
            recopper(p, polygons)
            with self.subTest(move=name):
                self.assertEqual(self.finding(g, n, uid(101))[0]["local"]["aspects"], ["layer"])
                x, y = p["pos"]
                recopper(p, [rect(x - 0.7, y - 0.5, x + 0.7, y + 0.5)])
                self.assertEqual(self.finding(g, n, uid(101))[0]["local"]["aspects"], ["layer", "shape"])

    def test_copper_that_cannot_be_compared_is_unknown(self):
        g = board()
        x, y = g["pads"][1]["pos"]
        recopper(g["pads"][1], [rect(x - 0.5, y - 0.5, x + 0.5, y + 0.5,
                                     holes=[[[x, y - 0.2], [x + 0.9, y - 0.2], [x + 0.9, y + 0.2], [x, y + 0.2]]])])
        entry, _ = self.finding(g, moved(g, turn=33.3), uid(101))
        self.assertEqual(entry["local"]["classification"], "unknown")

    def test_diff_reports_the_same_local_change_beside_its_aspects(self):
        g = board()
        n = moved(g, dx=3.0)
        n["pads"][1]["net"] = "Q"
        r = diff(g, n, base_fills="refilled", new_fills="refilled")
        self.assertTrue(r["ok"], r)
        entries = {e["id"]: e for e in r["data"]["identity"]["modified"]}
        self.assertEqual(entries[uid(100)]["local"]["classification"], "rigid_move")
        self.assertIn("shape", entries[uid(100)]["aspects"])
        self.assertEqual(entries[uid(101)]["local"]["aspects"], ["net"])

    def test_diff_compares_the_selected_fill_state(self):
        g, n = board(), board()
        x, y = n["pads"][1]["pos"]
        n["pads"][1]["copper_by_fill"]["saved"] = {"F.Cu": [rect(x - 0.7, y - 0.5, x + 0.7, y + 0.5)]}
        modified = diff(g, n, base_fills="saved", new_fills="saved")["data"]["identity"]["modified"]
        self.assertEqual([(e["id"], e["local"]["fields"]) for e in modified], [(uid(101), ["copper"])])

    def test_a_field_one_extraction_lacks_is_ignored_only_when_diagnostic(self):
        fp = board()["footprints"][0]
        motion = _Motion(fp, {**fp, "pos": [2, 0]}, 0, ["F.Cu", "B.Cu"])
        x = zone(500, "G", ["F.Cu"], rect(0, 0, 4, 4), {"F.Cu": []}, footprint=J1)
        y = zone(500, "G", ["F.Cu"], rect(2, 0, 6, 4), {"F.Cu": []}, footprint=J1)
        for a, b, field in ((x, {**y, "name": "Z"}, None), ({**x, "name": "Z"}, y, None),
                            ({**x, "name": "A"}, {**y, "name": "B"}, "name"), (x, {**y, "other": 1}, "other"),
                            (x, {**y, "name": "Z", "net": "Q"}, "net")):
            with self.subTest(field=field):
                self.assertEqual(next(_unexplained("zones", a, b, motion, set(), 0.001), None), field)


class AppliedEdit(TempRun, unittest.TestCase):
    """J1 moves from (0, 0) to (3, -1.5); its pad 100 is immutable."""

    def setUp(self):
        self.run = self.make_run()
        self.base, self.new = board(), moved(board(), dx=3.0, dy=-1.5)
        self.spec = {**spec(self.base), "immutable": [uid(100)]}

    def applied(self, label, before, after, *, flipped=False, at=None):
        entry = {"candidate": f"manual:{label}", "at": at or f"time of {label}", "reason": f"reason of {label}"}
        self.run.meta["accepted"].append(entry)
        pose = [{"pos": pos, "rot": 0.0, "layer": "F.Cu"} for pos in (before, after)]
        write(self.run, f"reports/edit-{label}.json", {
            "label": label, "applied": dict(entry), "pcb": {"footprints": {"moved": [
                {"ref": "J1", "moved": True, "rotated": False, "flipped": flipped, "before": pose[0],
                 "after": pose[1]}]}}})

    def link(self):
        """(applied_edit of the moved footprint, summary) through the command."""
        self.run.save()
        for name, value in (("base", self.base), ("new", self.new), ("spec", self.spec)):
            write(self.run, f"scratch/{name}.json", value)
        _, out, err = kai_pcb("scope", self.run.path, *(x for name in ("base", "new", "spec")
                                                        for x in ("--" + name, f"scratch/{name}.json")))
        summary = json.loads(out)
        result = json.loads(Path(summary["result"]).read_text(encoding="utf-8"))
        entry, = data(result)["immutable"]["moved_footprints"]
        self.assertEqual(data(result)["immutable"]["state"], "changed")
        return entry["applied_edit"], summary

    def test_only_an_edit_that_made_exactly_this_move_is_linked(self):
        self.assertIsNone(self.link()[0])
        self.applied("elsewhere", [0, 0], [3, -1.4])
        self.applied("second-half", [1, 0], [3, -1.5])
        self.applied("other-side", [0, 0], [3, -1.5], flipped=True)
        found, before = self.link()
        self.assertIsNone(found)
        self.applied("place", [0, 0], [3, -1.5])
        found, after = self.link()
        self.assertEqual(found, {"label": "place", "at": "time of place", "reason": "reason of place"})
        self.assertEqual((before["summary"], before["ok"]), (after["summary"], after["ok"]))
        self.applied("again", [0, 0], [3, -1.5])
        self.assertEqual(self.link()[0]["label"], "again")
        for rollback in ({"reverted": [3, 4]}, {"reverted": [], "original": True, "accepted_count": 5}):
            self.run.meta["rollbacks"] = [rollback]
            self.assertIsNone(self.link()[0])

    def test_a_missing_or_foreign_report_is_named_and_never_linked(self):
        self.applied("gone", [0, 0], [3, -1.5])
        (self.run.reports / "edit-gone.json").unlink()
        self.applied("foreign", [0, 0], [3, -1.5])
        self.run.meta["accepted"][-1]["at"] = "later"
        found, summary = self.link()
        self.assertIsNone(found)
        self.assertEqual([("gone" in w, "foreign" in w) for w in summary["warnings"]], [(True, False), (False, True)])


class ScopeContracts(unittest.TestCase):
    def test_local_completion_and_explicit_overlap_not_global_opens(self):
        g = board()
        s = spec(g)
        s["connections"].append({**s["connections"][0], "id": "explicit-overlap"})
        r = scope(g, g, s)
        self.assertTrue(r["ok"], r)
        self.assertEqual(data(r)["summary"]["overall"], "complete")
        self.assertEqual(data(r)["counts"]["connected"], 2)
        self.assertEqual([p["id"] for p in data(r)["connections"][0]["components"][0]["pads"]],
                         [uid(100), uid(101), uid(102)])
        self.assertEqual(data(r)["critical_lock"]["state"], "not_evaluated")
        self.assertEqual(r["input_hashes"]["new/board"], "c" * 64)

    def test_exclusions_never_waive_disconnected_required_goal(self):
        g, n = board(), board()
        n["tracks"] = [t for t in n["tracks"] if t["id"] != uid(200)]
        r = scope(g, n, spec(g))
        self.assertEqual(data(r)["summary"]["overall"], "incomplete")
        self.assertEqual(data(r)["connections"][0]["status"], "disconnected")

    def test_endpoint_identity_net_and_ambiguity_are_unknown(self):
        g = board()
        for change in ("missing", "net", "number", "ambiguous"):
            with self.subTest(change=change):
                n = copy.deepcopy(g)
                if change == "missing":
                    n["pads"].pop(0)
                elif change == "net":
                    n["pads"][0]["net"] = "Q"
                elif change == "number":
                    n["pads"][0]["number"] = "99"
                else:
                    p = copy.deepcopy(n["pads"][0])
                    p["id"] = uid(999)
                    n["pads"].append(p)
                r = scope(g, n, spec(g))
                self.assertFalse(r["ok"])
                self.assertEqual(data(r)["connections"][0]["status"], "unknown")

    def test_repeated_physical_pad_numbers_require_explicit_uuid_endpoints(self):
        g = board()
        g["footprints"][0]["ref"] = "J5"
        g["nets"] = ["GND" if net == "P" else net for net in g["nets"]]
        for item in g["pads"] + g["tracks"]:
            if item["net"] == "P":
                item["net"] = "GND"
        g["pads"][0]["number"] = "2"
        s = spec(g)
        s["connections"] = [{"id": "local-return", "net": "GND",
                             "pads": [{"ref": "J5", "number": "2"}, {"ref": "J5", "number": "3"}]}]
        ambiguous = scope(g, g, s)
        self.assertFalse(ambiguous["ok"])
        self.assertEqual(data(ambiguous)["connections"][0]["status"], "unknown")
        self.assertIn("ambiguous pad number", " ".join(data(ambiguous)["connections"][0]["reasons"]))

        s["connections"][0]["pads"] = [{"uuid": uid(100)}, {"uuid": uid(101)},
                                      {"ref": "J5", "number": "3"}]
        resolved = scope(g, g, s)
        self.assertTrue(resolved["ok"], resolved)
        self.assertEqual(data(resolved)["summary"]["overall"], "complete")
        self.assertEqual([p["id"] for p in data(resolved)["connections"][0]["endpoints"]],
                         [uid(100), uid(101), uid(102)])
        n = copy.deepcopy(g)
        n["tracks"] = [t for t in n["tracks"] if t["id"] != uid(200)]
        self.assertEqual(data(scope(g, n, s))["connections"][0]["status"], "disconnected")

        for selector in ({"uuid": uid(100), "ref": "J5", "number": "2"},
                         {"uuid": uid(100), "extra": True}, {"uuid": "not-a-uuid"}):
            invalid = copy.deepcopy(s)
            invalid["connections"][0]["pads"][0] = selector
            with self.subTest(selector=selector), self.assertRaises(ContractError):
                scope(g, g, invalid)
        for target in (uid(999), uid(200), uid(102)):
            invalid = copy.deepcopy(s)
            invalid["connections"][0]["pads"][0] = {"uuid": target}
            rejected = scope(g, g, invalid)
            self.assertFalse(rejected["ok"])
            self.assertEqual(data(rejected)["connections"][0]["status"], "unknown")
        for change in ("missing", "net", "number", "identity"):
            with self.subTest(change=change):
                n = copy.deepcopy(g)
                if change == "missing":
                    n["pads"].pop(0)
                elif change == "net":
                    n["pads"][0]["net"] = "Q"
                elif change == "number":
                    n["pads"][0]["number"] = "99"
                else:
                    n["pads"][0]["id"] = uid(999)
                rejected = scope(g, n, s)
                self.assertFalse(rejected["ok"])
                self.assertEqual(data(rejected)["connections"][0]["status"], "unknown")

    def test_refilled_complete_extraction_required(self):
        g = board()
        for change in ("saved", "unsupported", "counterfactual"):
            with self.subTest(change=change):
                n = copy.deepcopy(g)
                if change == "saved":
                    n["provenance"]["fill_mode"] = "saved"
                    for p in n["pads"] + n["vias"]:
                        p["copper_by_fill"]["refilled"] = None
                    for z in n["zones"]:
                        z["fills"]["refilled"] = None
                elif change == "unsupported":
                    n["unsupported"] = [{"kind": "tracks", "id": uid(900), "reason": "unsupported"}]
                else:
                    n["provenance"]["simulated_removals"] = [uid(200)]
                r = scope(g, n, spec(g))
                self.assertFalse(r["ok"])
                self.assertEqual(data(r)["summary"]["overall"], "unknown")

    def test_binding_and_unique_goal_contract(self):
        g = board()
        for change in ("hash", "duplicate"):
            s = spec(g)
            if change == "hash":
                s["input_hashes"]["board"] = "a" * 64
            else:
                s["connections"].append(copy.deepcopy(s["connections"][0]))
            with self.subTest(change=change), self.assertRaises(ValueError):
                scope(g, g, s)

    def test_immutable_canonical_equivalence_fill_and_property_identity(self):
        g, n = board(), board()
        s = spec(g)
        s["immutable"] += [uid(200), uid(500)]
        n["tracks"][0]["start"], n["tracks"][0]["end"] = n["tracks"][0]["end"], n["tracks"][0]["start"]
        n["zones"][0]["fills"]["refilled"] = {"F.Cu": []}
        r = scope(g, n, s)
        self.assertEqual(data(r)["immutable"]["state"], "unchanged")
        n["footprints"][0]["ref"] = "OTHER"
        r = scope(g, n, s)
        self.assertEqual(data(r)["immutable"]["state"], "changed")
        self.assertNotEqual(data(r)["summary"]["overall"], "complete")

    def test_explicit_critical_copper_lock_is_separate(self):
        g, n = board(), board()
        s = spec(g)
        s["critical_copper"] = [uid(200)]
        r = scope(g, n, s)
        self.assertEqual(data(r)["critical_lock"]["state"], "unlocked")
        self.assertEqual(data(r)["summary"]["overall"], "complete")
        n["tracks"][0]["locked"] = True
        self.assertEqual(data(scope(g, n, s))["critical_lock"]["state"], "locked")
        n["tracks"][0]["id"] = uid(999)
        s["critical_copper"] = [uid(999)]
        self.assertEqual(data(scope(g, n, s))["critical_lock"]["state"], "locked")

    def test_cli_requires_scope_inputs(self):
        parser = argparse.ArgumentParser()
        pcb.add_parser(parser.add_subparsers())
        args = parser.parse_args(["pcb", "scope", "run", "--base", "baseline", "--new", "current",
                                  "--spec", "scratch/scope.json"])
        self.assertEqual((args.pcb_cmd, args.base, args.new), ("scope", "baseline", "current"))
        self.assertEqual(args.fn.__name__, "cmd_scope")
