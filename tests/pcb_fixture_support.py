"""Tiny public PCB fixtures; all dimensions and expected invariants are hand chosen.

These builders emit native KiCad text, not output from the extractor under test.
Four copper layers, a 30 mm square outline with a 4 mm square cut-out, radius
2 mm semicircle, two disconnected 3 mm tracks, annular/slot/custom pads and
overlapping zones exercise downstream geometry consumers without private data.
"""
import json
from pathlib import Path


def uid(number):
    return f"10000000-0000-0000-0000-{number:012x}"


def ring_points(x0, y0, x1, y1):
    return f"(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))"


def segment(number, start, end, *, net=1, layer="F.Cu", width=0.25):
    return (f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) '
            f'(width {width}) (layer "{layer}") (net {net}) (uuid "{uid(number)}"))')


def zone(number, bounds, *, net=1, layer="F.Cu", saved=(), rule=False, name=""):
    rules = ("(keepout (tracks not_allowed) (vias not_allowed) (pads allowed) "
             "(copperpour not_allowed) (footprints allowed))") if rule else ""
    fills = "".join(f'(filled_polygon (layer "{layer}") {ring_points(*rect)})' for rect in saved)
    return (f'(zone (net {net}) (net_name "{"" if net == 0 else "A"}") (layer "{layer}") '
            f'(uuid "{uid(number)}") (name "{name}") (hatch edge 0.5) (connect_pads (clearance 0.2)) '
            '(min_thickness 0.2) (filled_areas_thickness no) '
            f'{rules} (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3)) '
            f'(polygon {ring_points(*bounds)}) {fills})')


def footprint(extra=""):
    font = "(effects (font (size 1 1) (thickness 0.15)))"
    # The custom pad's anchor is inside its left bar; four bars enclose a
    # 2x2 hole in a 4x4 outer rectangle (12 mm² copper, no physical drill).
    bars = [(-0.25, -2, 0.75, 2), (2.75, -2, 3.75, 2),
            (0.75, -2, 2.75, -1), (0.75, 1, 2.75, 2)]
    primitives = "".join(f"(gr_poly {ring_points(*r)} (width 0) (fill yes))" for r in bars)
    return f'''(footprint "Test:Geometry" (layer "F.Cu") (uuid "{uid(100)}") (at 4 18)
      (clearance 0.4)
      (property "Reference" "J1" (at 0 -3) (layer "F.SilkS") (uuid "{uid(101)}") {font})
      (property "Value" "fixture" (at 0 3) (layer "F.Fab") (uuid "{uid(102)}") {font})
      (fp_rect (start -2 -3) (end 13 3) (stroke (width 0.05) (type default))
        (fill none) (layer "F.CrtYd") (uuid "{uid(103)}"))
      (pad "1" thru_hole circle (at 0 0) (size 3 3) (drill 1)
        (layers "*.Cu" "*.Mask") (clearance 0.25) (net 1 "A") (uuid "{uid(110)}"))
      (pad "1" thru_hole oval (at 4 0 45) (size 4 3) (drill oval 2 1)
        (layers "*.Cu" "*.Mask") (net 1 "A") (uuid "{uid(111)}"))
      (pad "2" smd custom (at 9 0) (size 0.3 0.3) (layers "F.Cu")
        (net 1 "A") (uuid "{uid(112)}")
        (options (clearance outline) (anchor rect)) (primitives {primitives}))
      (pad "" np_thru_hole circle (at 2 6) (size 1 1) (drill 1)
        (layers "*.Cu" "*.Mask") (uuid "{uid(113)}"))
      {zone(120, (-1, -1, 1, 1), net=0, rule=True, name="antenna")}
      {extra}
    )'''


def geometry_board(*, unsupported=False, footprint_extra="", extra="", zones=True):
    graphic = (f'(gr_rect (start 25 25) (end 26 26) (stroke (width 0.1) (type default)) '
               f'(fill solid) (layer "F.Cu") (uuid "{uid(300)}"))') if unsupported else ""
    return f'''(kicad_pcb (version 20241229) (generator "pcbnew") (generator_version "9.0")
      (general (thickness 1.6)) (paper "A4")
      (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)
        (9 "F.SilkS" user "f.silkscreen") (13 "F.Paste" user) (1 "F.Mask" user)
        (3 "B.Mask" user) (25 "Edge.Cuts" user) (31 "F.CrtYd" user "f.courtyard")
        (35 "F.Fab" user))
      (setup (pad_to_mask_clearance 0))
      (net 0 "") (net 1 "A")
      (gr_rect (start 0 0) (end 30 30) (stroke (width 0.05) (type default))
        (fill none) (layer "Edge.Cuts") (uuid "{uid(1)}"))
      (gr_rect (start 12 10) (end 16 14) (stroke (width 0.05) (type default))
        (fill none) (layer "Edge.Cuts") (uuid "{uid(2)}"))
      {segment(10, (2, 2), (5, 2))}
      {segment(11, (20, 2), (23, 2))}
      (arc (start 5 10) (mid 7 8) (end 9 10) (width 0.25) (layer "F.Cu")
        (net 1) (uuid "{uid(12)}") (locked yes))
      (via (at 8 14) (size 1) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1) (uuid "{uid(20)}"))
      (via blind (at 22 20) (size 0.8) (drill 0.3) (layers "F.Cu" "In1.Cu")
        (net 1) (uuid "{uid(21)}"))
      {footprint(footprint_extra)}
      {zone(200, (1, 1, 10, 15), saved=[(2, 3, 4, 5), (6, 3, 8, 5)]) if zones else ""}
      {zone(201, (5, 3, 11, 16), saved=[(5, 4, 9, 6)]) if zones else ""}
      (group "fixture" (uuid "{uid(400)}") (members "{uid(12)}" "{uid(100)}"))
      {graphic}
      {extra}
    )'''


def make_run(path: Path, *, unsupported=False):
    """Populate a synthetic run under a caller-owned temporary runs directory."""
    work = path / "work" / "p"
    original = path / "original" / "p"
    work.mkdir(parents=True)
    original.mkdir(parents=True)
    (path / "scratch").mkdir()
    (path / "run.json").write_text(json.dumps({
        "kind": "project", "project_rel_dir": "p", "project_name": "p", "copied_dirs": ["p"],
    }), encoding="utf-8")
    project = {"board": {"design_settings": {"rules": {"min_clearance": 0.1, "min_hole_clearance": 0.3}}},
               "net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}}
    for root in (work, original):
        (root / "p.kicad_pcb").write_text(geometry_board(unsupported=unsupported), encoding="utf-8")
        (root / "p.kicad_pro").write_text(json.dumps(project), encoding="utf-8")
        (root / "p.kicad_dru").write_text("(version 1)\n", encoding="utf-8")
    return path


def build_fidelity_fixture(path, case):
    """KiCad-Python builder for independent review regression boards."""
    import pcbnew

    path = Path(path)
    if case == "unused":
        fills = "".join(zone(n, (5, 21, 16, 28), layer=layer)
                        for n, layer in ((520, "F.Cu"), (521, "In1.Cu")))
        path.write_text(geometry_board(zones=False, extra=fills), encoding="utf-8")
    elif case == "paste":
        extra = "".join(
            f'(pad "" smd rect (at {x} 8) (size 1 1) (layers "{layer}") (uuid "{uid(n)}"))'
            for x, layer, n in ((0, "F.Paste", 500), (2, "B.Paste", 501)))
        path.write_text(geometry_board(footprint_extra=extra), encoding="utf-8")
    elif case == "technical_names":
        extra = "".join(
            f'(pad "" smd rect (at {x} 8) (size 1 1) (layers "{layer}") (uuid "{uid(n)}"))'
            for x, layer, n in ((0, "F.SilkS", 540), (2, "B.CrtYd", 541)))
        path.write_text(geometry_board(footprint_extra=extra), encoding="utf-8")
    elif case == "text_artwork":
        texts = "".join(
            f'(gr_text "O" (at {x} 24 {angle}) (layer "F.Cu") (uuid "{uid(n)}") '
            '(effects (font (size 2 2) (thickness 0.2))))'
            for n, x, angle in ((530, 8, 0), (531, 14, 30), (532, 20, 0), (533, 26, 30)))
        path.write_text(geometry_board(extra=texts), encoding="utf-8")
    elif case == "graphics":
        extra = f'''
          (fp_rect (start 0 5) (end 4 9) (stroke (width 0.2) (type default))
            (fill none) (layer "F.Cu") (uuid "{uid(510)}"))
          (fp_poly (pts (xy 5 5) (xy 9 5) (xy 9 6) (xy 6 6) (xy 6 8) (xy 5 8))
            (stroke (width 0) (type default)) (fill solid) (layer "F.Cu") (uuid "{uid(511)}"))
          (fp_text user "O" (at 10 8) (layer "F.Cu") (uuid "{uid(512)}")
            (effects (font (size 2 2) (thickness 0.2))))
        '''
        text = f'''(gr_text "O" (at 24 24) (layer "B.Cu") (uuid "{uid(513)}")
          (effects (font (size 2 2) (thickness 0.2))))'''
        path.write_text(geometry_board(footprint_extra=extra, extra=text), encoding="utf-8")
    board = pcbnew.LoadBoard(str(path))
    if case == "aliases":
        board.SetLayerName(pcbnew.F_Cu, "Top")
        board.SetLayerName(pcbnew.In1_Cu, "Ground")
    elif case == "unused":
        via = next(t for t in board.GetTracks() if t.m_Uuid.AsString() == uid(20))
        via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(12), pcbnew.FromMM(24)))
        via.SetRemoveUnconnected(True)
        via.SetKeepStartEnd(False)
        pad = next(p for f in board.GetFootprints() for p in f.Pads() if p.m_Uuid.AsString() == uid(110))
        pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(8), pcbnew.FromMM(24)))
        pad.SetRemoveUnconnected(True)
        pad.SetKeepTopBottom(False)
        for fill in board.Zones():
            fill.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_NEVER)
    elif case == "graphics":
        polygon = next(g for f in board.GetFootprints() for g in f.GraphicalItems()
                       if g.m_Uuid.AsString() == uid(511))
        polygon.SetNetCode(1)
    elif case == "text_artwork":
        for text in board.GetDrawings():
            if text.m_Uuid.AsString() in (uid(532), uid(533)):
                text.SetIsKnockout(True)
    if not pcbnew.SaveBoard(str(path), board, True):
        raise RuntimeError("fixture SaveBoard failed")
