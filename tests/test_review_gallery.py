"""kai review gallery: the offline board page, checked by parsing it and by comparing it with KiCad's geometry."""
from argparse import Namespace
import base64
import hashlib
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import unquote
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kai import core, library, pcb_io, review_gallery, run as run_module
from kai.pcb_snapshot import snapshot
from kai.run import Run
from pcb_fixture_support import geometry_board, make_run, segment, uid
from test_evidence import PAD, VIA, Case, viol
from test_lifecycle import kai
from test_pcb_query import D1, SW1, U1, geometry, rect
from test_pcb_query import uid as qid

KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()
HOSTILE = "</script><img src=x onerror=alert(1)>&@@DATA@@"
NS = "{http://www.w3.org/2000/svg}"


class Page(HTMLParser):
    """Tags, attributes and the raw text of style, script and data blocks as an HTML parser sees them."""

    def __init__(self, text):
        super().__init__()
        self.tags, self.blocks, self._open = [], [], None
        self.feed(text)
        self.svg = ET.fromstring(re.search(r'<svg id="board".*</svg>', text, re.S)[0])
        self.data = json.loads(next(t for a, t in self.blocks if a.get("id") == "data"))

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag in ("script", "style"):
            self.blocks.append([dict(attrs), ""])
            self._open = tag

    def handle_endtag(self, tag):
        if tag == self._open:
            self._open = None

    def handle_data(self, data):
        if self._open:
            self.blocks[-1][1] += data

    def layer(self, side, label):
        group, = (g for g in self.svg.iter(NS + "g") if g.get("data-side") == side)
        index = str([l["label"] for l in self.data["layers"]].index(label))
        found, = (g for g in group if g.get("data-l") == index)
        return found

    def mark(self, label):
        index, = (i for i, m in enumerate(self.data["marks"]) if m["label"].startswith(label))
        found, = (g for g in self.svg.iter(NS + "g") if g.get("data-m") == str(index))
        return found


def found(kind, subject, inputs=None):
    return {"kind": kind, "subject": subject, "inputs": inputs or {}}


def evidence(findings, *, states=(), consistency="stable", **rows):
    """An evidence.observe() result: findings F0, F1, ... with their label states (open when not given)."""
    findings = [{**f, "id": f"{f['kind']}:{i}", "text": f"F{i}"} for i, f in enumerate(findings)]
    states = [*states, *["open"] * len(findings)]
    rows = {"drc_strict": "current", "advisory": "current", "lands": "stale", "dispositions": "current"} | rows
    return {"consistency": consistency, "rows": {k: {"state": v} for k, v in rows.items()}, "found": findings,
            "items": [{"id": f["id"], "text": f["text"], "state": s, "source": f["kind"], "severity": None, "label": None}
                      for f, s in zip(findings, states)]}


def titled(group, uuid):
    return [e for e in group if (e.findtext(NS + "title") or "").endswith(uuid)]


def plot(body, view="0 0 100 100"):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{view}"><title>t</title>'
            f'<g style="fill:none; stroke:#000000; stroke-width:0.1000;">{body}</g></svg>').encode()


class ArtworkTest(unittest.TestCase):
    def test_strokes_are_joined_and_text_is_dropped(self):
        elements, points = review_gallery._artwork(plot(
            '<g transform="rotate(-90 1 2)"><text x="1" y="2">SECRET</text></g>'
            '<g class="stroked-text"><desc>SECRET</desc><path d="M9 9\nL8 8"/></g>'
            '<path d="M1.0000 2.0000\nL3 4"/><path d="M3 4 L5 6"/>'
            '<path style="fill:#000000; stroke:none; fill-rule:evenodd;" d="M 0,0 1,0 1,1 Z"/>'), "#abcdef")
        self.assertEqual(points, [(1, 2), (3, 4), (0, 0)])
        self.assertEqual(len(elements), 2)
        self.assertIn('d="M9 9 L8 8 M1.0000 2.0000 L3 4 M3 4 L5 6"', elements[0])
        self.assertIn('fill="#abcdef" fill-rule="evenodd"', elements[1])
        self.assertNotIn("SECRET", "".join(elements))

    def test_strokes_of_one_pen_keep_their_order_around_another_shape(self):
        elements, _ = review_gallery._artwork(plot(
            '<path d="M0 0 L1 1"/><circle cx="5" cy="6" r="2"/><circle cx="7" cy="6" r="2"/>'
            '<path d="M2 2 L3 3"/><path d="M4 4 L5 5"/>'), "#fff")
        self.assertEqual([re.findall(r' (?:d|cx)="([^"]+)"', e) for e in elements],
                         [["M0 0 L1 1"], ["5"], ["7"], ["M2 2 L3 3 M4 4 L5 5"]])

    def test_an_unknown_frame_element_or_colour_is_refused(self):
        for data in (plot("", "1 0 100 100"), plot('<path transform="scale(2)" d="M0 0 L1 1"/>'),
                     plot('<g transform="translate(1 0)"><path d="M0 0 L1 1"/></g>'), plot('<image href="x"/>'),
                     plot('<path style="fill:#FFFFFF" d="M0 0 L1 1"/>')):
            with self.assertRaises(ValueError):
                review_gallery._artwork(data, "#fff")


class StubbedTest(unittest.TestCase):
    """The command on canonical geometry, without KiCad."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patch = mock.patch.object(run_module, "RUNS", Path(temp.name).resolve() / "runs")
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(core.set_active_run, core._active_run)
        self.run = Run(make_run(run_module.RUNS / "r1"))
        self.boards = {"work": geometry(), "original": geometry()}
        self.art = {}
        self.models = {"state": "checked", "not_fitted": 0, "rows": []}
        self.after_load = lambda: None

    def load(self, run, name, selector, a, folders):
        g = self.boards[selector]
        g["provenance"]["input_hashes"] = pcb_io.input_hashes(run, pcb_io.resolve_board(run, selector))
        facts = {"copper_layers": g["layers"], "zones": [], "tracks": [], "vias": [],
                 "footprints": [{"id": f["id"], "ref": f["ref"], "value": HOSTILE, "pads": [], "pos": f["pos"],
                                 "rot": 0, "layer": f["side"] + ".Cu"} for f in g["footprints"]]}
        folders.append(pcb_io.allocate_output(run, "gallery-" + name))
        self.after_load()
        return {"selector": selector, "file": "p.kicad_pcb", "geometry": g, "facts": facts,
                "hashes": g["provenance"]["input_hashes"], "folder": folders[-1],
                "items": review_gallery._items(g, facts), "models": self.models,
                "art": self.art.get(selector, {"F.SilkS": ['<path d="M 1 2 L 3 4"></path>']})}

    def gallery(self, *argv):
        with mock.patch.object(review_gallery, "_load", side_effect=self.load):
            rc, out, err = kai("review", "gallery", self.run.path, *argv)
        self.assertIsInstance(out, dict, err)
        self.assertEqual(core.sha256_file(self.run.path / out["manifest"]["path"]), out["manifest"]["sha256"])
        self.assertEqual(list((self.run.path / "scratch/pcb").glob("*")), [])
        return rc, out

    def change_work(self):
        board = self.run.project_files("work")["pcb"]
        board.write_text(board.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    def test_changes_are_marked_on_their_own_side(self):
        self.change_work()
        work = self.boards["work"]
        wider, gone = work["tracks"][0], work["tracks"].pop(2)
        wider["width"] = 0.6
        rc, out = self.gallery()
        self.assertEqual((rc, out["errors"]), (0, []))
        self.assertEqual(out["marks"], {"changed": 1, "before": 2, "fill": 0, "land": 0, "finding": 0, "area": 0})
        text = (self.run.path / out["page"]["path"]).read_text(encoding="utf-8")
        page = Page(text)
        after, = titled(page.mark("Added or changed"), wider["id"])
        self.assertAlmostEqual(min(float(v) for v in re.findall(r"[\d.]+", after.get("d"))), 9.7, delta=0.01)
        self.assertEqual(len(page.mark("Removed or changed")), 2)
        self.assertEqual(len(titled(page.layer("before", "B.Cu"), gone["id"])), 1)
        self.assertEqual(titled(page.layer("after", "B.Cu"), gone["id"]), [])
        row, = (r for r in page.data["findings"] if r["text"].startswith("Removed"))
        self.assertEqual((row["side"], row["box"][1::2]), ("before", [20 - gone["width"] / 2, 23 + gone["width"] / 2]))
        # Each side lists its own length and counts, not the after board's.
        name = gone["net"]
        for side, tracks in (("after", work["tracks"]), ("before", self.boards["original"]["tracks"])):
            net, = (n for n in page.data["nets"] if n["text"][side].startswith(name + ":"))
            length = sum(math.dist(t["start"], t["end"]) for t in tracks if t["net"] == name)
            self.assertIn(f"{length:.2f} mm of track", net["text"][side])
        self.assertNotEqual(net["text"]["after"], net["text"]["before"])
        self.assertIn(core.sha256_file(self.run.project_files("work")["pcb"]), text)
        self.assertIn("View only, not evidence", text)
        self.assertNotIn(str(self.run.path), text)

    def test_the_lists_carry_board_coordinates_and_board_text_as_data(self):
        rc, out = self.gallery()
        self.assertEqual(rc, 0, out)
        page = Page((self.run.path / out["page"]["path"]).read_text(encoding="utf-8"))
        self.assertNotIn("before", page.data["sides"])  # the same files: nothing to compare
        self.assertEqual(page.data["board_box"], [0, 0, 50, 50])
        parts = {c["id"]: c for c in page.data["sides"]["after"]["components"]}
        self.assertEqual((parts[U1]["box"], parts[U1]["text"]), ([3, 3, 8, 7], f"U1 {HOSTILE}  F x 5 y 5"))
        self.assertNotIn("img", [t for t, _ in page.tags])
        net, = (i for i, n in enumerate(page.data["nets"]) if n["text"]["after"].startswith("SIG:"))
        copper = page.layer("after", "F.Cu")
        self.assertEqual(sum(e.get("data-n") == str(net) for e in copper), 3)  # two tracks and U1.1
        pad, = (e for e in copper if "pad U1.1 " in e.findtext(NS + "title"))
        numbers = [float(v) for v in re.findall(r"[\d.]+", pad.get("d"))]
        self.assertEqual((min(numbers), max(numbers)), (4.5, 5.5))

    def test_only_the_page_s_own_style_and_script_are_admitted(self):
        _, out = self.gallery()
        text = (self.run.path / out["page"]["path"]).read_text(encoding="utf-8")
        page = Page(text)
        policy = next(a["content"] for t, a in page.tags if a.get("http-equiv"))
        self.assertIn("default-src 'none'", policy)
        style, data, script = (t for _, t in page.blocks)
        for block in (style, script):
            self.assertIn(base64.b64encode(hashlib.sha256(block.encode()).digest()).decode(), policy)
        for tag, attributes in page.tags:
            self.assertNotIn(tag, ("link", "img", "iframe", "object", "embed", "base", "form"))
            self.assertFalse([k for k in attributes if k in ("src", "href", "style") or k.startswith("on")], tag)
        self.assertEqual(set(re.findall(r"https?://[^\"' ]+", text)), {"http://www.w3.org/2000/svg"})

    def test_changes_without_a_mark_are_named(self):
        self.change_work()
        self.boards["work"]["outline"] = [rect(0, 0, 50, 51)]
        self.art["work"] = {"F.SilkS": ['<path d="M 1 2 L 3 5"></path>'], "F.Mask": []}
        _, out = self.gallery()
        self.assertEqual((out["errors"], out["marks"]["changed"]), ([], 0))
        self.assertEqual(out["unmarked_changes"], ["Edge.Cuts", "F.SilkS"])  # an empty mask layer is no change
        page = Page((self.run.path / out["page"]["path"]).read_text(encoding="utf-8"))
        self.assertEqual([(r["text"].split()[0], r["box"]) for r in page.data["findings"]],
                         [("Edge.Cuts", [0, 0, 50, 51]), ("F.SilkS", [0, 0, 50, 51])])

    def test_a_land_cut_before_is_cut_further_not_newly_cut(self):
        side = {"facts": None, "items": {U1: {"box": [0, 0, 1, 1], "label": "pad"}}}
        land = {"id": U1, "layer": "F.Cu"}
        for key, word in (("new", "Newly cut: "), ("worse", "Cut changed: ")):
            changes = {"lands": {"new": [], "worse": [], key: [land | {"text": "T"}]}, "rule_areas": {"relaxed": []}}
            with mock.patch("kai.board_findings.board_changes", return_value=changes), \
                    mock.patch("kai.board_findings.cut_lands",
                               return_value={"numbered": [land], "unnumbered": [], "off_board": []}), \
                    mock.patch("kai.board_findings.rule_areas", return_value=[]):
                rows, _ = review_gallery._findings(side, side, [])
            self.assertEqual([r["text"] for r in rows], [word + "T"])

    def page(self, out):
        return Page((self.run.path / out["page"]["path"]).read_text(encoding="utf-8"))

    def test_saved_findings_are_marked_at_their_item_or_saved_position(self):
        track, zone, silk = qid(40), qid(20), qid(999)
        seen = evidence([
            found("drc_item", {"items": [zone, track]}, {"positions": [[zone, {"x": 1, "y": 1}]]}),
            found("drc_item", {"items": [U1, silk]}, {"positions": [[U1, {"x": 2, "y": 2}], [silk, {"x": 7, "y": 8}]]}),
            found("drc_item", {"items": [silk]}, {"positions": [[silk, {"x": 9, "y": 30}]]}),
            found("drc_item", {"items": []}, {"positions": []}),
            found("advisory", {"objects": [D1.upper()]}, {"label": "confirmed"}),
            found("advisory", {}, {"label": "contradicted"}),
            found("cut_land", {"pad": U1, "layer": "F.Cu"}),
            found("other", {"items": [track]})], states=["expired", "labelled"])
        with mock.patch("kai.evidence.observe", return_value=seen):
            _, out = self.gallery()
        self.assertEqual((out["errors"], out["marks"]["finding"]), ([], 5))
        self.assertEqual(out["saved_findings"], {"drc_strict": {"state": "current", "shown": 4},
                                                 "advisory": {"state": "current", "shown": 1},
                                                 "lands": {"state": "stale", "shown": 0}})
        page = self.page(out)
        rows = page.data["findings"]
        self.assertEqual([r["text"] for r in rows], [
            "Strict DRC, expired: F0", "Strict DRC, labelled: F1", "Strict DRC, open: F2",
            "Strict DRC, open: F3 (no position known)", "Analyzer, open: F4"])
        self.assertEqual([r["box"] for r in rows], [  # the track, not the zone; a silkscreen item is its saved position
            [9.875, 9.875, 13.125, 14.125], [3, 3, 8, 7], [8.7, 29.7, 9.3, 30.3], [0, 0, 50, 50], [44, 19, 46, 21]])
        mark = page.mark("Strict DRC and analyzer findings: 5")
        for uuid in (track, zone, U1, D1):
            self.assertTrue(titled(mark, uuid), uuid)
        self.assertEqual([(e.get("cx"), e.get("cy")) for e in mark if (e.findtext(NS + "title") or "")[:6] == "Strict"],
                         [("7", "8"), ("9", "30")])
        text = (self.run.path / out["page"]["path"]).read_text(encoding="utf-8")
        self.assertIn("Strict DRC 4 | Analyzer 1 | Cut land labels stale, not shown", text)

    def test_an_item_without_shape_is_marked_at_its_saved_position(self):
        items = {U1: {"box": None}, D1: {"box": [0, 0, 1, 1]}}
        seen = evidence([found("drc_item", {"items": [U1]}, {"positions": [[U1, {"x": 7, "y": 8}]]}),
                         found("advisory", {"parts": [D1]}, {"label": "open"})])
        seen["items"][1]["objects"] = [D1]  # the row names the item, the subject does not
        marks = {}
        with mock.patch("kai.evidence.observe", return_value=seen):
            rows, points, _ = review_gallery._saved_findings(None, items, [], marks)
        self.assertEqual([(r["text"], r["box"]) for r in rows],
                         [("Strict DRC, open: F0", [6.7, 7.7, 7.3, 8.3]), ("Analyzer, open: F1", [0, 0, 1, 1])])
        self.assertEqual((len(points), marks), (1, {D1: {"finding"}}))

    def test_a_zero_never_stands_for_findings_that_are_not_shown(self):
        def label(seen, *argv):
            with mock.patch("kai.evidence.observe", return_value=seen):
                _, out = self.gallery(*argv)
            page = (self.run.path / out["page"]["path"]).read_text(encoding="utf-8")
            return self.page(out).data["marks"][0]["label"].removeprefix("Strict DRC and analyzer findings: "), page, out
        self.assertEqual(label(evidence([]))[0], "0")
        self.assertEqual(label(evidence([], drc_strict="not_run"))[0], "0 (not complete, see the page header)")
        self.assertEqual(label(evidence([], advisory="incomplete"))[0], "0 (not complete, see the page header)")
        self.assertEqual(label(None, "--board", "original")[0], "not shown")
        seen = evidence([])
        seen["rows"]["drc_strict"]["excluded"] = 3
        _, page, out = label(seen)
        self.assertIn("Strict DRC 0, 3 excluded in KiCad not shown | Analyzer 0 |", page)
        self.assertEqual(out["saved_findings"]["drc_strict"], {"state": "current", "shown": 0, "excluded": 3})
        seen = evidence([found("advisory", {"objects": []}), found("advisory", {"objects": []})])
        for item, severity in zip(seen["items"], ("info", "warning")):
            item.update(severity=severity, label="open")
        text, page, _ = label(seen)
        self.assertEqual(text, "1")
        self.assertIn("Analyzer 1, 1 info entries not shown |", page)

    def test_findings_that_cannot_be_judged_are_named_not_shown(self):
        rows = [found("drc_item", {"items": [U1]}, {"positions": []})]
        for change, state in (({"consistency": "unstable"}, "unstable"), ({"items": "unreadable"}, "unreadable"),
                              ({"drc_strict": "not_run"}, "not_run")):
            with self.subTest(state=state), \
                    mock.patch("kai.evidence.observe", return_value=evidence(rows, **change)):
                _, out = self.gallery()
                self.assertEqual((out["marks"]["finding"], out["saved_findings"]["drc_strict"]),
                                 (0, {"state": state, "shown": 0}))
                self.assertIn(f"Strict DRC {state.replace('_', ' ')}, not shown",
                              (self.run.path / out["page"]["path"]).read_text(encoding="utf-8"))
        with mock.patch("kai.evidence.observe", return_value=evidence(rows, dispositions="unreadable")):
            _, out = self.gallery()
        self.assertEqual(self.page(out).data["findings"][0]["text"], "Strict DRC, label unreadable: F0")
        with mock.patch("kai.evidence.observe", side_effect=AssertionError("only work has saved findings")):
            _, out = self.gallery("--board", "original")
        self.assertEqual((out["errors"], out["saved_findings"]), ([], None))

    def test_a_listed_cut_land_gains_its_label_only(self):
        rows, marks = [{"id": U1, "layer": "F.Cu", "text": "Cut land: T"}], {}
        seen = evidence([found("cut_land", {"pad": U1.upper(), "layer": "F.Cu"})], states=["labelled"], lands="current")
        with mock.patch("kai.evidence.observe", return_value=seen):
            out, points, states = review_gallery._saved_findings(None, {}, rows, marks)
        self.assertEqual((out, points, marks, rows[0]["text"]), ([], [], {}, "Cut land: T (labelled)"))
        self.assertEqual(states["lands"], {"state": "current", "shown": 1})

    def test_missing_models_have_a_tab_of_their_own(self):
        self.models = {"state": "checked", "not_fitted": 2,
                       "rows": [{"id": SW1, "state": "unresolved"}, {"id": D1, "state": "no_model"}]}
        _, out = self.gallery()
        rows = self.page(out).data["sides"]["after"]["models"]
        self.assertEqual([(r["text"], r["id"]) for r in rows], [
            (f"D1 {HOSTILE}  F  no 3D model", D1), (f"SW1 {HOSTILE}  B  3D model not found", SW1),
            ("2 footprints marked do not populate: 3D models not checked", None)])
        self.assertEqual(rows[1]["box"], [24, 4, 26, 6])
        self.assertEqual(out["models"], {"state": "checked", "not_fitted": 2,
                                         "without_model": {"unresolved": 1, "no_model": 1}})
        self.models = {"state": "not_checked", "reason": "why"}
        _, out = self.gallery()
        self.assertEqual([r["text"] for r in self.page(out).data["sides"]["after"]["models"]],
                         ["3D models were not checked: why"])

    def test_model_states_come_from_the_board_file_without_paths(self):
        g, board = geometry(), self.run.project_files("work")["pcb"]
        (board.parent / "m.step").write_text("ISO-10303-21;", encoding="utf-8")
        parts = {U1: '(model "${KIPRJMOD}/m.step")', SW1: '(model "${KIPRJMOD}/gone.step")', D1: "(attr smd dnp)"}

        def models(parts, general="(general (thickness 1.6))"):
            board.write_text(f"(kicad_pcb {general} " + "".join(
                f'(footprint "L:X" (uuid "{u}") {body})' for u, body in parts.items()) + ")", encoding="utf-8")
            with mock.patch.object(library, "USER_CONFIG", board.parent / "none"):
                return review_gallery._models(self.run, "work", board, g, 60)
        self.assertEqual(models(parts), {"state": "checked", "not_fitted": 1,
                                         "rows": [{"id": SW1, "state": "unresolved"}]})
        self.assertEqual(models({U1: ""})["state"], "not_checked")
        self.assertEqual(models(parts, "")["reason"], "the board file has no thickness")

    def other_gallery(self):
        """A gallery of a second run; (run, result)"""
        first, self.run = self.run, Run(make_run(run_module.RUNS / "r 2#"))
        try:
            return self.run, self.gallery()[1]
        finally:
            self.run = first

    def index(self, *galleries):
        rc, out, err = kai("review", "gallery-index", self.run.path, *galleries)
        self.assertEqual(rc, 0, err)
        self.assertEqual(core.sha256_file(self.run.path / out["manifest"]["path"]), out["manifest"]["sha256"])
        path = self.run.path / out["page"]["path"]
        return out, path, path.read_text(encoding="utf-8")

    def test_an_index_links_the_galleries_of_several_runs(self):
        other, theirs = self.other_gallery()
        mine = self.gallery()[1]
        before = {p: p.read_bytes() for p in other.path.rglob("*") if p.is_file()}
        seen = evidence([])
        seen["rows"].update(gate={"state": "current", "status": "PASS"},
                            final={"state": "stale", "verdict": "PASS"})
        folder = self.run.path / Path(mine["page"]["path"]).parent
        with mock.patch("kai.evidence.observe", return_value=seen):
            out, path, text = self.index(folder, folder / "gallery.json", f"r 2#/{theirs['manifest']['path']}")
        self.assertEqual([(u["run_id"], u["board_state"], u["gate"], u["final"]) for u in out["units"]],
                         [("r1", "current", "PASS", "stale: PASS"), ("r 2#", "current", "PASS", "stale: PASS")])
        links = re.findall(r'href="([^"]+)"', text)
        self.assertEqual([(path.parent / unquote(link)).resolve() for link in links],
                         [self.run.path / mine["page"]["path"], other.path / theirs["page"]["path"]])
        self.assertTrue(all(link.startswith("../") and "#" not in link and " " not in link for link in links))
        self.assertIn(theirs["board_sha256"], text)
        self.assertNotIn(str(self.run.path.parent), text)
        style = re.search("<style>(.*?)</style>", text, re.S)[1]
        self.assertIn(base64.b64encode(hashlib.sha256(style.encode()).digest()).decode(), text)
        self.assertIn("default-src 'none'", text)
        self.assertNotIn("<script", text)
        self.assertEqual(before, {p: p.read_bytes() for p in other.path.rglob("*") if p.is_file()})
        self.assertEqual(core._active_run, self.run.path)

    def test_an_index_names_a_stale_board_and_an_unreadable_state(self):
        mine = self.gallery()[1]
        self.change_work()
        with mock.patch("kai.evidence.observe", return_value=evidence([], consistency="unstable")):
            out, _, text = self.index(self.run.path / mine["manifest"]["path"])
        unit, = out["units"]
        self.assertEqual((unit["board_state"], unit["gate"]), ("stale", "files changed while they were read"))
        self.assertIn("stale: board, project or rules file changed since the page was made", text)
        self.run.project_files("work")["pcb"].unlink()
        out, _, _ = self.index(self.run.path / mine["manifest"]["path"])
        self.assertEqual(out["units"][0]["board_state"], "missing")

    def test_an_index_refuses_what_is_no_intact_gallery(self):
        mine = self.gallery()[1]
        page, record = (self.run.path / mine[k]["path"] for k in ("page", "manifest"))
        folders = list((self.run.path / "scratch/review").iterdir())

        def refused(ref, reason):
            rc, _, err = kai("review", "gallery-index", self.run.path, ref)
            self.assertEqual(rc, 2, err)
            self.assertIn(reason, err)
            self.assertEqual(list((self.run.path / "scratch/review").iterdir()), folders)
        good = page.read_bytes()
        page.write_bytes(good + b" ")
        refused(record, "the page is not the one")
        page.write_bytes(good)
        outside = self.run.path.parent.parent / "scratch" / "review" / "x"
        outside.mkdir(parents=True)
        (outside / "gallery.json").write_bytes(record.read_bytes())
        refused(outside, "not a run folder")
        refused(self.run.path, "expected a folder scratch/review/<id>/")
        refused("//host/share/scratch/review/x", "UNC")
        core.write_json(record, core.read_json(record) | {"complete": False})
        refused(record, "not a finished gallery")

    def test_a_board_changed_meanwhile_leaves_no_page(self):
        self.after_load = self.change_work
        rc, out = self.gallery()
        self.assertEqual((rc, out["complete"], out["page"]), (1, False, None))
        self.assertIn("stale", out["errors"][0])
        self.assertEqual([p.name for p in (self.run.path / out["manifest"]["path"]).parent.iterdir()], ["gallery.json"])

    def test_unsupported_geometry_and_an_oversized_page_are_refused(self):
        with mock.patch.object(review_gallery, "MAX_PAGE_BYTES", 1000):
            rc, out = self.gallery()
        self.assertEqual((rc, out["page"]), (1, None))
        self.boards["work"]["unsupported"] = [{"id": None, "kind": "zones", "reason": "odd"}]
        rc, out = self.gallery()
        self.assertEqual((rc, out["page"]), (1, None))
        self.assertIn("incomplete", out["errors"][0])

    def test_default_before_board(self):
        self.change_work()
        for board, base, expected in (("work", None, "original"), ("original", None, None), ("work", "none", None),
                                      ("original", "work", "work")):
            self.assertEqual(review_gallery._base(self.run, Namespace(board=board, base=base))[0], expected)

    def test_every_run_writes_a_new_folder(self):
        _, first = self.gallery()
        page = self.run.path / first["page"]["path"]
        page.write_text("the user's notes", encoding="utf-8")
        _, second = self.gallery()
        self.assertNotEqual(first["page"]["path"], second["page"]["path"])
        self.assertEqual(page.read_text(encoding="utf-8"), "the user's notes")


class SavedEvidenceTest(Case):
    def test_the_evidence_view_gives_the_fields_the_marks_need(self):
        self.strict = [viol("hole_clearance", VIA, PAD), viol("silk_overlap", qid(999))]
        self.ok("drc", self.dir, "--strict")
        self.ok("facts", self.dir)
        run, marks = Run(self.dir), {}
        listed = [{"id": self.facts["footprints"][0]["pads"][0]["id"].lower(), "layer": "F.Cu", "text": "Cut land"}]
        items = {VIA: {"box": [0, 0, 1, 1]}, PAD: {"box": [0, 0, 2, 2]}}
        rows, points, states = review_gallery._saved_findings(run, items, listed, marks)
        self.assertEqual(states, {"drc_strict": {"state": "current", "shown": 2},
                                  "advisory": {"state": "not_run", "shown": 0},
                                  "lands": {"state": "current", "shown": 1}})
        self.assertEqual({r["text"].split(":")[1].strip(): r["box"] for r in rows},
                         {"hole_clearance": [0, 0, 1, 1], "silk_overlap": [0.7, 0.7, 1.3, 1.3]})
        self.assertEqual((len(points), marks, listed[0]["text"]),
                         (1, {VIA: {"finding"}, PAD: {"finding"}}, "Cut land (open)"))
        self.edit("(at 1 1)", "(at 1 2)")
        rows, _, states = review_gallery._saved_findings(run, items, listed, {})
        self.assertEqual((rows, {s["state"] for s in states.values()}), ([], {"stale", "not_run"}))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadGalleryTest(unittest.TestCase):
    def test_page_agrees_with_kicad(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(core.set_active_run, core._active_run)
        silk = (f'(gr_line (start 20 25) (end 24 26.5) (stroke (width 0.2) (type default)) (layer "F.SilkS") '
                f'(uuid "{uid(700)}")) (gr_text "{HOSTILE}" (at 6 27) (layer "F.SilkS") (uuid "{uid(701)}") '
                '(effects (font (size 1 1) (thickness 0.15))))')
        with mock.patch.object(run_module, "RUNS", Path(temp.name).resolve() / "runs"):
            run = Run(make_run(run_module.RUNS / "r1"))
            before = geometry_board(extra=silk).replace('"A"', f'"{HOSTILE}"')
            # The cut-out grows into pad J1.2, the part's rule area allows tracks, one track moves, one is new.
            after = before.replace("(end 16 14)", "(end 16 17)").replace(
                "(tracks not_allowed)", "(tracks allowed)").replace(
                    "(start 20 2) (end 23 2)", "(start 20 3) (end 23 3)")
            after = after.rstrip().removesuffix(")") + segment(13, (20, 5), (22, 5)) + ")"
            files = {"original": before, "work": after}
            for name, text in files.items():
                run.project_files(name)["pcb"].write_text(text, encoding="utf-8")
            trees = {p: p.read_bytes() for t in files for p in (run.path / t).rglob("*") if p.is_file()}
            rc, out, err = kai("review", "gallery", run.path, "--fills", "refilled")
            self.assertEqual((rc, out["errors"]), (0, []), err)
            self.assertEqual(trees, {p: p.read_bytes() for p in trees})
            page = Page((run.path / out["page"]["path"]).read_text(encoding="utf-8"))
            manifest = core.read_json(run.path / out["manifest"]["path"])
            truth = snapshot(run, "work", fills="refill").result["data"]
        self.assertEqual(manifest["sides"]["after"]["outline_box_mm"], [0, 0, 30, 30])
        self.assertEqual(manifest["sides"]["after"]["marked_not_drawn"], [])
        self.assertNotIn("img", [t for t, _ in page.tags])
        # Copper: every vertex of a pad and the ends of a track, against a second extraction.
        pad, = (p for p in truth["pads"] if p["id"] == uid(112))
        drawn, = titled(page.layer("after", "F.Cu"), uid(112))
        numbers = [float(v) for v in re.findall(r"-?[\d.]+", drawn.get("d"))]
        points = {(round(x, 3), round(y, 3)) for x, y in zip(numbers[::2], numbers[1::2])}
        self.assertEqual(points, {(round(x, 3), round(y, 3)) for poly in pad["copper"]["F.Cu"]
                                  for ring in (poly["outer"], *poly["holes"]) for x, y in ring})
        for side, y in (("after", 3), ("before", 2)):
            track, = titled(page.layer(side, "F.Cu"), uid(11))
            self.assertEqual(track.get("d"), f"M 20 {y} L 23 {y}")
        # Silkscreen: KiCad's plot in the same frame, its text as strokes only.
        strokes = " ".join(e.get("d") for e in page.layer("after", "F.SilkS"))
        self.assertIn("M20.0000 25.0000 L24.0000 26.5000", strokes)
        self.assertNotIn("B.SilkS", [l["label"] for l in page.data["layers"]])
        marked = {label: {e.findtext(NS + "title").split()[-1] for e in page.mark(label)}
                  for label in ("Added", "Removed", "Cut", "Rule")}
        self.assertLessEqual({uid(11), uid(13)}, marked["Added"])
        self.assertIn(uid(11), marked["Removed"])
        self.assertEqual((marked["Cut"], marked["Rule"]), ({uid(112)}, {uid(120)}))
        texts = [r["text"] for r in page.data["findings"]]
        self.assertTrue(any(t.startswith("Newly cut: pad J1.2 keeps") for t in texts), texts)
        self.assertTrue(any(t.startswith("Relaxed: ") and "tracks no longer forbidden" in t for t in texts), texts)
        self.assertEqual([(r["text"], r["id"]) for r in page.data["sides"]["after"]["models"]],
                         [("J1 fixture  F  no 3D model", uid(100))])

    def test_moved_hole_without_copper_is_marked_and_empty_copper_text_is_no_error(self):
        def board(x):
            return geometry_board(extra=(
                f'(gr_text " " (at 6 27) (layer "F.Cu") (uuid "{uid(701)}") (effects (font (size 1 1)))) '
                f'(footprint "H" (layer "F.Cu") (uuid "{uid(800)}") (at {x} 25) (property "Reference" "H1" '
                f'(at 0 0) (layer "F.SilkS") (uuid "{uid(802)}") (effects (font (size 1 1) (thickness 0.15)))) '
                f'(pad "" np_thru_hole circle (at 0 0) (size 2 2) '
                f'(drill 2) (layers "*.Cu" "*.Mask") (uuid "{uid(801)}")))'))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(core.set_active_run, core._active_run)
        with mock.patch.object(run_module, "RUNS", Path(temp.name).resolve() / "runs"):
            run = Run(make_run(run_module.RUNS / "r1"))
            for name, x in (("original", 20), ("work", 22)):
                run.project_files(name)["pcb"].write_text(board(x), encoding="utf-8")
            rc, out, err = kai("review", "gallery", run.path)
            self.assertEqual((rc, out["errors"]), (0, []), err)
            page = Page((run.path / out["page"]["path"]).read_text(encoding="utf-8"))
        for label, x in (("Added", 22), ("Removed", 20)):
            hole, = titled(page.mark(label), uid(801))
            self.assertEqual([float(hole.get(k)) for k in ("cx", "cy", "r")], [x, 25, 1])
        row, = (r for r in page.data["sides"]["after"]["pads"] if r["id"] == uid(801))
        self.assertEqual(row["box"], [21, 24, 23, 26])
        self.assertEqual(out["unmarked_changes"], ["B.Mask", "F.Mask", "F.SilkS"])

    def test_artwork_off_the_outline_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            board = Path(temp) / "p.kicad_pcb"
            board.write_text(geometry_board(), encoding="utf-8")
            run = Namespace(path=Path(temp))
            inside = {"outline": [rect(0, 0, 30, 30)]}
            with self.assertRaisesRegex(ValueError, "disagree by"):  # the cut-out's corners are no outline here
                review_gallery._plot(run, board, Path(temp), inside, 60)


if __name__ == "__main__":
    unittest.main()
