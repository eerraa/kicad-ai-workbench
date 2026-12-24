"""Phase 3 live KiCad 10 and integration regression tests:
1. Schematic staging (`kai edit` on `.kicad_sch`: auto ERC + XML netlist diff, stale work detection, apply).
2. Hash-bound `kai gate --status PASS` auto-invalidation on schematic or review evidence mutation, plus legacy PASS.
3. `kai export <run> jlcpcb` end-to-end (aux/absolute origin alignment, built-in/custom/profile rotation rules,
   bottom-layer mirroring, exclusion flags, LCSC mapping, deterministic zip, staging cleanup, release_status, refusals).
4. Multi-variant shared `kai.route-intent/1` recipe across independent Hotswap vs Solder runs.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kai import cli, core, edit as editmod, export as exportmod, lifecycle, pcb_io, pcb_route_intent, pcb_route_spec, project  # noqa: E402
from kai import run as runmod  # noqa: E402
from kai.core import read_json, sha256_file, write_json  # noqa: E402
from kai.run import Run  # noqa: E402
from test_acceptance import FONT, uid  # noqa: E402
from test_export import BANNER, drill_hits, gerber_extents, inside  # noqa: E402
from test_kicli import Capture, journal, snapshot  # noqa: E402

KICAD = core.KICAD_PY.exists() and core.KICAD_CLI.exists()

PRO_TEXT = json.dumps(
    {
        "board": {
            "design_settings": {
                "rules": {
                    "min_clearance": 0.15,
                    "min_hole_clearance": 0.25,
                    "min_track_width": 0.15,
                }
            }
        },
        "net_settings": {
            "classes": [
                {
                    "name": "Default",
                    "clearance": 0.2,
                    "track_width": 0.25,
                    "via_diameter": 0.6,
                    "via_drill": 0.3,
                }
            ]
        },
        "meta": {"filename": "p.kicad_pro", "version": 3},
    }
)


def _trailing_json(text: str) -> dict:
    idx = text.rfind("\n{")
    if idx < 0:
        return json.loads(text)
    return json.loads(text[idx + 1 :])


def kai(*argv) -> tuple[int, object, str]:
    """Run cli.main in-process, returning (exit_code, parsed_json_or_text, stderr)."""
    out, err = Capture(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main([str(x) for x in argv])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    text = out.getvalue()
    try:
        data: object = json.loads(text)
    except ValueError:
        data = text
    return code, data, err.getvalue()


def _pcb_setup(use_aux: bool, aux_origin: tuple[float, float] = (12.5, 8.25)) -> str:
    aux_flag = "yes" if use_aux else "no"
    return (
        "(setup\n"
        "  (pad_to_mask_clearance 0)\n"
        f"  (aux_axis_origin {aux_origin[0]} {aux_origin[1]})\n"
        "  (pcbplotparams\n"
        "    (layerselection 0x00010fc_ffffffff)\n"
        "    (plot_on_all_layers_selection 0x0000000_00000000)\n"
        "    (disableapertmacros no)\n"
        "    (usegerberextensions no)\n"
        "    (usegerberattributes yes)\n"
        "    (usegerberadvancedattributes yes)\n"
        "    (creategerberjobfile yes)\n"
        "    (svgprecision 6)\n"
        "    (plotframeref no)\n"
        "    (mode 1)\n"
        f"    (useauxorigin {aux_flag})\n"
        "    (subtractmaskfromsilk yes)\n"
        "    (outputformat 1)\n"
        "    (mirror no)\n"
        "    (drillshape 0)\n"
        "    (scaleselection 1)\n"
        '    (outputdirectory "plots")\n'
        "  )\n"
        ")"
    )


def _pcb_doc(
    items: list[str],
    *,
    nets: dict[str, int] | None = None,
    use_aux: bool = False,
    aux_origin: tuple[float, float] = (12.5, 8.25),
    width: float = 40.0,
    height: float = 30.0,
) -> str:
    net_map = nets if nets is not None else {"": 0, "A": 1, "GND": 2}
    layers = (
        '(0 "F.Cu" signal) (31 "B.Cu" signal) (34 "B.Paste" user) (35 "F.Paste" user) '
        '(36 "B.SilkS" user "B.Silkscreen") (37 "F.SilkS" user "F.Silkscreen") (38 "B.Mask" user) '
        '(39 "F.Mask" user) (44 "Edge.Cuts" user) (46 "B.CrtYd" user "B.Courtyard") '
        '(47 "F.CrtYd" user "F.Courtyard") (48 "B.Fab" user) (49 "F.Fab" user)'
    )
    stroke = '(stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")'
    edge = f'(gr_rect (start 0 0) (end {width} {height}) {stroke} (uuid "{uid(0xE1)}"))'
    nets_s = "".join(f'(net {n} "{name}")' for name, n in net_map.items())
    return (
        '(kicad_pcb (version 20240108) (generator "kai_test") (generator_version "8.0")\n'
        '  (general (thickness 1.6) (legacy_teardrops no))\n'
        '  (paper "A4")\n'
        f"  (layers {layers})\n"
        f"  {_pcb_setup(use_aux, aux_origin)}\n"
        f"  {nets_s}\n"
        f"  {edge}\n"
        f'  {" ".join(items)}\n'
        ")\n"
    )


def _pcb_fp(
    seed: int,
    ref: str,
    value: str,
    fpid: str,
    x: float,
    y: float,
    *,
    rot: float = 0.0,
    layer: str = "F.Cu",
    path: str = "",
    attrs: str = "smd",
    pads: list[tuple[str, float, float, str]] | None = None,
    pad_size: tuple[float, float] = (0.6, 0.5),
    net_map: dict[str, int] | None = None,
    pad_uuids: tuple[str, ...] | None = None,
) -> str:
    base = seed
    nm = net_map if net_map is not None else {"": 0, "A": 1, "GND": 2}
    silk = "B.SilkS" if layer == "B.Cu" else "F.SilkS"
    fab = "B.Fab" if layer == "B.Cu" else "F.Fab"
    pad_layers = '"B.Cu" "B.Paste" "B.Mask"' if layer == "B.Cu" else '"F.Cu" "F.Paste" "F.Mask"'
    path_s = f'(path "{path}") ' if path else ""
    attr_s = f"(attr {attrs}) " if attrs else ""
    props = (
        f'(property "Reference" "{ref}" (at 0 -1.4 {rot}) (layer "{silk}") (uuid "{uid(base + 1)}") {FONT})'
        f'(property "Value" "{value}" (at 0 1.4 {rot}) (layer "{fab}") (uuid "{uid(base + 2)}") {FONT})'
        f'(property "Datasheet" "" (at 0 0 0) (layer "{fab}") (hide yes) (uuid "{uid(base + 3)}") {FONT})'
        f'(property "Description" "" (at 0 0 0) (layer "{fab}") (hide yes) (uuid "{uid(base + 4)}") {FONT})'
    )
    pad_specs = pads if pads is not None else [("1", -0.5, 0.0, "A"), ("2", 0.5, 0.0, "GND")]
    pad_forms = []
    for i, (num, px, py, net_name) in enumerate(pad_specs):
        pu = pad_uuids[i] if pad_uuids and i < len(pad_uuids) else uid(base + 8 + i)
        pad_forms.append(
            f'(pad "{num}" smd roundrect (at {px} {py} {rot}) (size {pad_size[0]} {pad_size[1]}) '
            f'(layers {pad_layers}) (roundrect_rratio 0.25) (net {nm[net_name]} "{net_name}") (uuid "{pu}"))'
        )
    return (
        f'(footprint "{fpid}" (layer "{layer}") (uuid "{uid(base)}") (at {x} {y} {rot}) '
        f'{path_s}{attr_s}{props}{"".join(pad_forms)})'
    )


def _pcb_seg(seed: int, net_id: int, x1: float, y1: float, x2: float, y2: float, layer: str = "F.Cu", w: float = 0.25) -> str:
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "{layer}") (net {net_id}) (uuid "{uid(seed)}"))'


def _pcb_via(seed: int, net_id: int, x: float, y: float) -> str:
    return f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {net_id}) (uuid "{uid(seed)}"))'


def _lib_sym_r() -> str:
    return (
        '(symbol "Local:R" (in_bom yes) (on_board yes)\n'
        '  (property "Reference" "R" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        '  (property "Value" "R" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        '  (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '  (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '  (symbol "R_1_1"\n'
        '    (pin passive line (at 0 2.54 270) (length 1.27) '
        '(name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))\n'
        '    (pin passive line (at 0 -2.54 90) (length 1.27) '
        '(name "~" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))\n'
        "  )\n"
        ")"
    )


def _sch_prop(name: str, value: str, x: float, y: float, *, hide: bool = False) -> str:
    h = " (hide yes)" if hide else ""
    return f'(property "{name}" "{value}" (at {x} {y} 0) (effects (font (size 1.27 1.27)){h}))'


def _sch_sym(
    ref: str,
    value: str,
    fpid: str,
    sym_uuid: str,
    root_uuid: str,
    x: float,
    y: float,
    *,
    pin_seed: int,
    in_bom: bool = True,
    on_board: bool = True,
    dnp: bool = False,
    extra_fields: dict[str, str] | None = None,
    project_name: str = "p",
) -> str:
    props = [
        _sch_prop("Reference", ref, x, y - 4),
        _sch_prop("Value", value, x, y + 4),
        _sch_prop("Footprint", fpid, x, y + 6, hide=True),
        _sch_prop("Datasheet", "~", x, y + 8, hide=True),
    ]
    for idx, (fk, fv) in enumerate((extra_fields or {}).items()):
        props.append(_sch_prop(fk, fv, x, y + 10 + idx * 2, hide=True))
    pins = f'(pin "1" (uuid "{uid(pin_seed)}")) (pin "2" (uuid "{uid(pin_seed + 1)}"))'
    return (
        f'(symbol (lib_id "Local:R") (at {x} {y} 0) (unit 1) '
        f'(in_bom {"yes" if in_bom else "no"}) (on_board {"yes" if on_board else "no"}) '
        f'(dnp {"yes" if dnp else "no"}) (uuid "{sym_uuid}")\n'
        f'  {" ".join(props)}\n'
        f"  {pins}\n"
        f'  (instances (project "{project_name}" (path "/{root_uuid}" (reference "{ref}") (unit 1))))\n'
        ")"
    )


def _sch_glabel(name: str, x: float, y: float, seed: int) -> str:
    return (
        f'(global_label "{name}" (shape passive) (at {x} {y} 0) '
        f'(effects (font (size 1.27 1.27))) (uuid "{uid(seed)}"))'
    )


def _sch_nc(x: float, y: float, seed: int) -> str:
    return f'(no_connect (at {x} {y}) (uuid "{uid(seed)}"))'


def _sch_doc(root_uuid: str, body: list[str]) -> str:
    return (
        '(kicad_sch (version 20250114) (generator "kai_test") (generator_version "10.0")\n'
        f'  (uuid "{root_uuid}")\n'
        '  (paper "A4")\n'
        f"  (lib_symbols {_lib_sym_r()})\n"
        f'  {" ".join(body)}\n'
        ")\n"
    )


def build_clean_two_resistor_project(
    root_dir: Path,
    *,
    r1_val: str = "10k",
    r2_val: str = "10k",
    use_aux: bool = False,
) -> Path:
    """Create a minimal ERC-clean, DRC-clean, parity-clean 2-resistor KiCad 10 project."""
    proj = root_dir / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    root_u, s1, s2 = uid(0x70001), uid(0x70011), uid(0x70012)
    # Pin 1 of Local:R is at (x, y - 2.54), Pin 2 is at (x, y + 2.54).
    sch = _sch_doc(
        root_u,
        [
            _sch_sym("R1", r1_val, "Resistor_SMD:R_0603_1608Metric", s1, root_u, 50, 50, pin_seed=0x70100),
            _sch_glabel("A", 50, 47.46, 0x70110),
            _sch_glabel("GND", 50, 52.54, 0x70111),
            _sch_sym("R2", r2_val, "Resistor_SMD:R_0603_1608Metric", s2, root_u, 80, 50, pin_seed=0x70120),
            _sch_glabel("A", 80, 47.46, 0x70130),
            _sch_glabel("GND", 80, 52.54, 0x70131),
        ],
    )
    # R1 at (10, 10): pad 1 at (9.5, 10) net A, pad 2 at (10.5, 10) net GND.
    # R2 at (20, 10): pad 1 at (19.5, 10) net A, pad 2 at (20.5, 10) net GND.
    # Route net A above (y=8) and net GND below (y=12) so 0 DRC errors and 0 unconnected items.
    pcb = _pcb_doc(
        [
            _pcb_fp(0x71000, "R1", r1_val, "Resistor_SMD:R_0603_1608Metric", 10, 10, path=f"/{root_u}/{s1}"),
            _pcb_fp(0x71100, "R2", r2_val, "Resistor_SMD:R_0603_1608Metric", 20, 10, path=f"/{root_u}/{s2}"),
            _pcb_seg(0x72001, 1, 9.5, 10.0, 9.5, 8.0),
            _pcb_seg(0x72002, 1, 9.5, 8.0, 19.5, 8.0),
            _pcb_seg(0x72003, 1, 19.5, 8.0, 19.5, 10.0),
            _pcb_seg(0x72004, 2, 10.5, 10.0, 10.5, 12.0),
            _pcb_seg(0x72005, 2, 10.5, 12.0, 20.5, 12.0),
            _pcb_seg(0x72006, 2, 20.5, 12.0, 20.5, 10.0),
        ],
        use_aux=use_aux,
    )
    (proj / "p.kicad_pro").write_text(PRO_TEXT, encoding="utf-8")
    (proj / "p.kicad_sch").write_text(sch, encoding="utf-8")
    (proj / "p.kicad_pcb").write_text(pcb, encoding="utf-8")
    return proj / "p.kicad_pro"


def build_jlcpcb_project(root_dir: Path, *, use_aux: bool) -> Path:
    """Create a rich synthetic KiCad 10 project covering JLCPCB origin, rotations, LCSC, and all exclusion flags."""
    proj = root_dir / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    root_u = uid(0x80001)
    s_r1, s_q1, s_u1, s_q2, s_u2 = uid(0x80011), uid(0x80012), uid(0x80013), uid(0x80014), uid(0x80015)
    s_dnp, s_nobom, s_nopos, s_nobrd = uid(0x80016), uid(0x80017), uid(0x80018), uid(0x80019)

    # Net A connects R1.1 (F.Cu) via a drill-hit via to Q2.1 (B.Cu).
    # All other component pins are cleanly marked no_connect so ERC=0 errors and DRC=0 errors/0 unconnected.
    sch_items = [
        # Top built-in R_0603 (+0 deg) with LCSC
        _sch_sym("R1", "10k", "Resistor_SMD:R_0603_1608Metric", s_r1, root_u, 40, 40,
                 pin_seed=0x80100, extra_fields={"LCSC": "C25804"}),
        _sch_glabel("A", 40, 37.46, 0x80200),
        _sch_nc(40, 42.54, 0x80201),
        # Top built-in SOT-23 (+180 deg) with LCSC
        _sch_sym("Q1", "2N7002", "Package_TO_SOT_SMD:SOT-23", s_q1, root_u, 60, 40,
                 pin_seed=0x80110, extra_fields={"LCSC": "C8545"}),
        _sch_nc(60, 37.46, 0x80202),
        _sch_nc(60, 42.54, 0x80203),
        # Top built-in SOIC-8 (+270 deg) with LCSC
        _sch_sym("U1", "AT24C256", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", s_u1, root_u, 80, 40,
                 pin_seed=0x80120, extra_fields={"LCSC": "C6482"}),
        _sch_nc(80, 37.46, 0x80204),
        _sch_nc(80, 42.54, 0x80205),
        # Bottom built-in SOT-23 (rot 30) without LCSC
        _sch_sym("Q2", "BSS138", "Package_TO_SOT_SMD:SOT-23", s_q2, root_u, 100, 40,
                 pin_seed=0x80130),
        _sch_glabel("A", 100, 37.46, 0x80206),
        _sch_nc(100, 42.54, 0x80207),
        # Top unmatched custom footprint without LCSC
        _sch_sym("U2", "MYSENS", "CustomLib:MySensor_LGA6", s_u2, root_u, 120, 40,
                 pin_seed=0x80140),
        _sch_nc(120, 37.46, 0x80208),
        _sch_nc(120, 42.54, 0x80209),
        # DNP part
        _sch_sym("R_DNP", "0R", "Resistor_SMD:R_0603_1608Metric", s_dnp, root_u, 40, 80,
                 pin_seed=0x80150, dnp=True, extra_fields={"LCSC": "C21189"}),
        _sch_nc(40, 77.46, 0x80210),
        _sch_nc(40, 82.54, 0x80211),
        # exclude_from_bom part (in_bom=False; still in CPL!)
        _sch_sym("R_NOBOM", "100R", "Resistor_SMD:R_0603_1608Metric", s_nobom, root_u, 60, 80,
                 pin_seed=0x80160, in_bom=False),
        _sch_nc(60, 77.46, 0x80212),
        _sch_nc(60, 82.54, 0x80213),
        # exclude_from_pos_files part (board attr exclude_from_pos_files; still in BOM!)
        _sch_sym("R_NOPOS", "22k", "Resistor_SMD:R_0603_1608Metric", s_nopos, root_u, 80, 80,
                 pin_seed=0x80170, extra_fields={"LCSC": "C23345"}),
        _sch_nc(80, 77.46, 0x80214),
        _sch_nc(80, 82.54, 0x80215),
        # exclude_from_board part (on_board=False; not placed on PCB)
        _sch_sym("R_NOBRD", "MECH", "Resistor_SMD:R_0603_1608Metric", s_nobrd, root_u, 100, 80,
                 pin_seed=0x80180, on_board=False, extra_fields={"LCSC": "C99999"}),
        _sch_nc(100, 77.46, 0x80216),
        _sch_nc(100, 82.54, 0x80217),
    ]
    sch = _sch_doc(root_u, sch_items)

    # Matching NC nets are unnecessary when using KiCad's automatic unconnected net numbering?
    # Note: pads with net 0 "" match no_connect pins cleanly in KiCad 10 DRC parity!
    # For R1.1 (at 8, 10, rot=90 -> local (-0.5, 0) rotated 90 deg CCW in KiCad is (0, +0.5) or (0, -0.5)).
    # To keep the segment hitting exact pad centers regardless of rotation sign, place R1 pad 1 at (0, 0) and pad 2 at (1.5, 0),
    # and Q2 pad 1 at (0, 0) and pad 2 at (1.5, 0)!
    nm = {"": 0, "A": 1}
    pcb_items = [
        # Keep symmetric pads around origin (0.0 mm offset) so built-in test parts represent real symmetric SMD parts.
        # R1 at (8, 10) rot=90 F.Cu: pad 1 local (-0.75, 0) -> board (8.0, 10.75) in KiCad Y-down.
        _pcb_fp(0x81000, "R1", "10k", "Resistor_SMD:R_0603_1608Metric", 8, 10, rot=90, layer="F.Cu",
                path=f"/{root_u}/{s_r1}", pads=[("1", -0.75, 0.0, "A"), ("2", 0.75, 0.0, "")], net_map=nm),
        _pcb_fp(0x81100, "Q1", "2N7002", "Package_TO_SOT_SMD:SOT-23", 16, 10, rot=0, layer="F.Cu",
                path=f"/{root_u}/{s_q1}", pads=[("1", -0.8, 0.0, ""), ("2", 0.8, 0.0, "")], net_map=nm),
        _pcb_fp(0x81200, "U1", "AT24C256", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", 26, 10, rot=90, layer="F.Cu",
                path=f"/{root_u}/{s_u1}", pads=[("1", -0.8, 0.0, ""), ("2", 0.8, 0.0, "")], net_map=nm),
        # Q2 at (16, 20) rot=30 B.Cu: pad 1 at (0, 0) flanked symmetrically by pads 2 & 3 -> 0.0 mm origin offset!
        _pcb_fp(0x81300, "Q2", "BSS138", "Package_TO_SOT_SMD:SOT-23", 16, 20, rot=30, layer="B.Cu",
                path=f"/{root_u}/{s_q2}",
                pads=[("1", 0.0, 0.0, "A"), ("2", -0.8, 0.0, ""), ("3", 0.8, 0.0, "")], net_map=nm),
        _pcb_fp(0x81400, "U2", "MYSENS", "CustomLib:MySensor_LGA6", 28, 20, rot=45, layer="F.Cu",
                path=f"/{root_u}/{s_u2}", pads=[("1", -0.8, 0.0, ""), ("2", 0.8, 0.0, "")], net_map=nm),
        _pcb_fp(0x81500, "R_DNP", "0R", "Resistor_SMD:R_0603_1608Metric", 8, 22, rot=0, layer="F.Cu",
                path=f"/{root_u}/{s_dnp}", attrs="smd dnp",
                pads=[("1", -0.8, 0.0, ""), ("2", 0.8, 0.0, "")], net_map=nm),
        _pcb_fp(0x81600, "R_NOBOM", "100R", "Resistor_SMD:R_0603_1608Metric", 12, 26, rot=0, layer="F.Cu",
                path=f"/{root_u}/{s_nobom}", attrs="smd exclude_from_bom",
                pads=[("1", -0.8, 0.0, ""), ("2", 0.8, 0.0, "")], net_map=nm),
        _pcb_fp(0x81700, "R_NOPOS", "22k", "Resistor_SMD:R_0603_1608Metric", 22, 26, rot=0, layer="F.Cu",
                path=f"/{root_u}/{s_nopos}", attrs="smd exclude_from_pos_files",
                pads=[("1", -0.8, 0.0, ""), ("2", 0.8, 0.0, "")], net_map=nm),
        # Board-only fiducial (not in schematic)
        _pcb_fp(0x81800, "FID1", "Fiducial", "Fiducial:Fiducial_1mm_Mask2mm", 4, 4, rot=0, layer="F.Cu",
                path="", attrs="smd board_only",
                pads=[("1", 0.0, 0.0, "")], net_map=nm),
        # Route net A from R1.1 (8, 10.75) on F.Cu -> via at (12, 15) -> Q2.1 (16, 20) on B.Cu
        _pcb_seg(0x82001, 1, 8.0, 10.75, 12.0, 15.0, layer="F.Cu"),
        _pcb_via(0x82002, 1, 12.0, 15.0),
        _pcb_seg(0x82003, 1, 12.0, 15.0, 16.0, 20.0, layer="B.Cu"),
    ]
    pcb = _pcb_doc(pcb_items, nets=nm, use_aux=use_aux, aux_origin=(12.5, 8.25))

    (proj / "p.kicad_pro").write_text(PRO_TEXT, encoding="utf-8")
    (proj / "p.kicad_sch").write_text(sch, encoding="utf-8")
    (proj / "p.kicad_pcb").write_text(pcb, encoding="utf-8")
    return proj / "p.kicad_pro"


def parse_cpl_csv(path: Path) -> tuple[list[str], dict[str, dict[str, str]]]:
    with open(path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = list(reader.fieldnames or [])
        rows = {row["Designator"]: row for row in reader}
    return header, rows


def parse_bom_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with open(path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = list(reader.fieldnames or [])
        rows = list(reader)
    return header, rows


class Phase3RunBase(unittest.TestCase):
    """Isolated temporary runs/ and archive/ workspace per test; zero residue in repo or runs/."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.runs = self.root / "runs"
        self.outside = self.root / "outside"
        self.outside.mkdir()
        for patcher in (
            mock.patch.object(core, "RUNS", self.runs),
            mock.patch.object(project, "RUNS", self.runs),
            mock.patch.object(lifecycle, "RUNS", self.runs),
            mock.patch.object(runmod, "RUNS", self.runs),
            mock.patch.object(lifecycle, "ARCHIVE", self.root / "archive"),
            mock.patch.object(project, "tool_versions", lambda: {}),
            mock.patch.object(project, "source_git_state", lambda path: None),
            mock.patch.object(project, "_git_toplevel", lambda path: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(core.set_active_run, None)

    def start_run(self, pro: Path, name: str) -> Path:
        code, ctx, err = kai("start", pro, "--new", "--name", name, "--profile", "default")
        self.assertEqual(code, 0, err)
        self.assertIsInstance(ctx, dict, err)
        return Path(ctx["run"]).resolve()


# --------------------------------------------------------------------------
# 1. Schematic staging (`kai edit` on `.kicad_sch`)
# --------------------------------------------------------------------------

@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class SchematicStagingLiveTest(Phase3RunBase):
    def test_schematic_edit_auto_erc_diff_stale_refusal_and_apply(self):
        pro = build_clean_two_resistor_project(self.root / "src-sch")
        run_dir = self.start_run(pro, "sch-stage")
        work_sch = run_dir / "work" / "proj" / "p.kicad_sch"
        orig_sch_text = work_sch.read_text(encoding="utf-8")

        # (a) Prepare copy, modify .kicad_sch inside scratch/edit/<label>/, run --check.
        rc, prep_out, err = kai("edit", run_dir, "sch-v1", "--prepare")
        self.assertEqual(rc, 0, err)
        copy_sch = Path(prep_out["edit_copy"]) / "proj" / "p.kicad_sch"
        self.assertTrue(copy_sch.is_file())
        edited_text = orig_sch_text.replace('(property "Value" "10k"', '(property "Value" "4.7k"', 1)
        self.assertNotEqual(edited_text, orig_sch_text)
        copy_sch.write_text(edited_text, encoding="utf-8")

        rc, chk_out, err = kai("edit", run_dir, "sch-v1", "--check")
        self.assertEqual(rc, 0, err)
        self.assertIsInstance(chk_out, str)
        self.assertIn("SCHEMATIC CHANGED", chk_out)
        self.assertIn("ERC work -> copy", chk_out)
        self.assertIn("schematic diff vs work", chk_out)

        rep_path = run_dir / "reports" / "edit-sch-v1.json"
        rep = read_json(rep_path)
        self.assertTrue(rep["schematic_changed"])
        self.assertEqual(rep["work_changed_since_prepare"], [])
        self.assertIn("erc", rep)
        self.assertEqual(rep["erc"]["work"]["errors"], 0, rep["erc"])
        self.assertEqual(rep["erc"]["copy"]["errors"], 0, rep["erc"])
        self.assertEqual(rep["erc"]["regressions"], [])
        self.assertIn("schematic_diff", rep)
        diff_file = Path(rep["schematic_diff"]["report"])
        self.assertEqual(diff_file, run_dir / "reports" / "edit-sch-v1" / "schematic-diff.json")
        self.assertTrue(diff_file.is_file())
        diff_disk = read_json(diff_file)
        self.assertIn("R1", diff_disk["components_changed"])
        self.assertEqual(diff_disk["components_changed"]["R1"][0]["value"], "10k")
        self.assertEqual(diff_disk["components_changed"]["R1"][1]["value"], "4.7k")
        # work/ is still untouched before --apply.
        self.assertEqual(work_sch.read_text(encoding="utf-8"), orig_sch_text)

        # (b) Stale detection: prepare a second copy, mutate work/ afterwards -> --check flags stale, --apply refuses.
        rc, stale_prep, err = kai("edit", run_dir, "sch-stale", "--prepare")
        self.assertEqual(rc, 0, err)
        stale_copy_sch = Path(stale_prep["edit_copy"]) / "proj" / "p.kicad_sch"
        stale_copy_sch.write_text(
            orig_sch_text.replace('(property "Value" "10k"', '(property "Value" "2.2k"', 1),
            encoding="utf-8",
        )
        # Mutate work/ AFTER --prepare.
        mutated_work_text = orig_sch_text + "\n"
        work_sch.write_text(mutated_work_text, encoding="utf-8")

        rc, stale_chk_out, err = kai("edit", run_dir, "sch-stale", "--check")
        self.assertEqual(rc, 0, err)
        self.assertIn("STALE: work changed since prepare", stale_chk_out)
        stale_rep = read_json(run_dir / "reports" / "edit-sch-stale.json")
        self.assertTrue(stale_rep["work_changed_since_prepare"])
        self.assertIn("proj/p.kicad_sch", stale_rep["work_changed_since_prepare"])

        rc, _out, err = kai("edit", run_dir, "sch-stale", "--apply", "--reason", "should fail stale")
        self.assertEqual(rc, 2)
        self.assertIn("work/ changed since this copy was prepared", err)
        self.assertEqual(work_sch.read_text(encoding="utf-8"), mutated_work_text)

        # (c) Clean staged schematic edit promotes via --apply with snapshot and journal entry.
        rc, clean_prep, err = kai("edit", run_dir, "sch-clean", "--prepare")
        self.assertEqual(rc, 0, err)
        clean_copy_sch = Path(clean_prep["edit_copy"]) / "proj" / "p.kicad_sch"
        clean_edited = mutated_work_text.replace('(property "Value" "10k"', '(property "Value" "4.7k"', 1)
        clean_copy_sch.write_text(clean_edited, encoding="utf-8")
        rc, _out, err = kai("edit", run_dir, "sch-clean", "--check")
        self.assertEqual(rc, 0, err)

        rc, apply_out, err = kai("edit", run_dir, "sch-clean", "--apply", "--reason", "promote R1 4.7k")
        self.assertEqual(rc, 0, err)
        apply_rec = apply_out if isinstance(apply_out, dict) else _trailing_json(str(apply_out))
        self.assertIsInstance(apply_rec, dict, apply_out)
        self.assertEqual(work_sch.read_text(encoding="utf-8"), clean_edited)
        snap_dir = Path(apply_rec["snapshot"])
        self.assertTrue(snap_dir.is_dir())
        sidecar = snap_dir.with_suffix(".json")
        self.assertTrue(sidecar.is_file())
        sidecar_data = read_json(sidecar)
        self.assertIn("proj/p.kicad_sch", sidecar_data["files"].values())
        snap_rel = next(k for k, v in sidecar_data["files"].items() if v == "proj/p.kicad_sch")
        self.assertEqual((snap_dir / snap_rel).read_text(encoding="utf-8"), mutated_work_text)

        ev = [e for e in journal(run_dir) if e.get("event") == "manual-edit"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["candidate"], "manual:sch-clean")
        self.assertIn("promote R1 4.7k", ev[0]["reason"])
        applied_rep = read_json(run_dir / "reports" / "edit-sch-clean.json")
        self.assertIn("applied", applied_rep)
        self.assertIn("proj/p.kicad_sch", applied_rep["applied"]["copied"])


# --------------------------------------------------------------------------
# 2. Hash-bound `kai gate --status PASS` auto-invalidation
# --------------------------------------------------------------------------

@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class GateHashBindingInvalidationTest(Phase3RunBase):
    def _seed_evidence(self, run_dir: Path) -> None:
        rc, _out, err = kai("erc", run_dir, "--force")
        self.assertEqual(rc, 0, err)
        write_json(run_dir / "analysis" / "deep_review.json", {"reviewed": True, "version": 1})
        write_json(run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(run_dir)),
            "gate_output": "PASS", "verified_by_severity": {},
        })

    def _assert_invalidated_everywhere(
        self, run_dir: Path, label: str, expected_needle: str, *, rerun_final: bool = True
    ) -> None:
        run = Run(run_dir)
        gi = exportmod.gate_integrity(run)
        self.assertEqual(gi["status"], "INVALIDATED", gi)
        self.assertFalse(gi["valid"])
        self.assertTrue(gi["invalidated"])
        self.assertTrue(any(expected_needle in r for r in gi["reasons"]), (expected_needle, gi["reasons"]))

        banner = run.gate_banner()
        self.assertIsNotNone(banner)
        self.assertIn("INVALIDATED", banner)

        # kai export MUST be UNVERIFIED EXPERIMENT (checked before kai final, which regenerates reports/erc-work.json).
        rc, _out, err = kai("export", run_dir, "pos", "--label", label)
        self.assertEqual(rc, 0, err)
        self.assertIn(BANNER, err)
        man = read_json(run_dir / "exports" / label / "manifest.json")
        self.assertEqual(man["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertEqual(man["gate"]["status"], "INVALIDATED")
        self.assertTrue(
            any("schematic gate PASS invalidated" in r for r in man["release_reasons"]),
            man["release_reasons"],
        )

        # kai final MUST fail (exit 1), even if re-run.
        attempts = (1, 2) if rerun_final else (1,)
        for attempt in attempts:
            rc, _out, err = kai("final", run_dir)
            self.assertEqual(rc, 1, f"attempt {attempt}: {err}")
            fin = read_json(run_dir / "reports" / "final.json")
            self.assertEqual(fin["gate_integrity"]["status"], "INVALIDATED")
            self.assertEqual(fin["verdict"]["status"], "FAIL")
            self.assertTrue(
                any("schematic gate PASS invalidated" in r for r in fin["verdict"]["reasons"]),
                fin["verdict"]["reasons"],
            )

    def test_gate_pass_binding_invalidation_paths_and_legacy_compat(self):
        pro = build_clean_two_resistor_project(self.root / "src-gate")
        run_dir = self.start_run(pro, "gate-inv")
        work_sch = run_dir / "work" / "proj" / "p.kicad_sch"

        self._seed_evidence(run_dir)
        rc, gate_rec, err = kai("gate", run_dir, "--status", "PASS", "--reason", "reviewed v1")
        self.assertEqual(rc, 0, err)
        bound = gate_rec["bound"]
        self.assertEqual(bound["outside_work"], [])
        self.assertEqual(bound["schematic_sheets"], {"proj/p.kicad_sch": sha256_file(work_sch)})
        for rel in exportmod.GATE_EVIDENCE_FILES:
            self.assertEqual(bound["evidence"][rel], exportmod._evidence_digest(Run(run_dir), rel), rel)
        self.assertEqual(exportmod.gate_integrity(Run(run_dir))["status"], "PASS")
        self.assertIsNone(Run(run_dir).gate_banner())

        # (a) Direct mutation of work/ .kicad_sch -> INVALIDATED, final FAIL, export UNVERIFIED.
        work_sch.write_text(work_sch.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        self._assert_invalidated_everywhere(run_dir, "after-direct-sch", "proj/p.kicad_sch")

        # Re-recording PASS with stale evidence is refused; refreshing review evidence then PASS restores valid gate.
        rc_stale, _g, _err = kai("gate", run_dir, "--status", "PASS", "--reason", "stale after direct edit")
        self.assertEqual(rc_stale, 2)
        self._seed_evidence(run_dir)
        rc, _g, err = kai("gate", run_dir, "--status", "PASS", "--reason", "re-reviewed after direct edit")
        self.assertEqual(rc, 0, err)
        self.assertEqual(exportmod.gate_integrity(Run(run_dir))["status"], "PASS")
        self.assertIsNone(Run(run_dir).gate_banner())

        # (b) Staged mutation via `kai edit --apply` -> INVALIDATED, final FAIL, export UNVERIFIED.
        rc, prep, err = kai("edit", run_dir, "sch-inv", "--prepare")
        self.assertEqual(rc, 0, err)
        csch = Path(prep["edit_copy"]) / "proj" / "p.kicad_sch"
        csch.write_text(
            csch.read_text(encoding="utf-8").replace('(property "Value" "10k"', '(property "Value" "5.1k"', 1),
            encoding="utf-8",
        )
        rc, _o, err = kai("edit", run_dir, "sch-inv", "--check")
        self.assertEqual(rc, 0, err)
        rc, _o, err = kai("edit", run_dir, "sch-inv", "--apply", "--reason", "staged R1 update")
        self.assertEqual(rc, 0, err)
        self._assert_invalidated_everywhere(run_dir, "after-edit-apply", "proj/p.kicad_sch")

        # (c) Mutating each review evidence file independently invalidates PASS.
        for idx, rel in enumerate(exportmod.GATE_EVIDENCE_FILES):
            with self.subTest(evidence=rel):
                self._seed_evidence(run_dir)
                rc, _g, err = kai("gate", run_dir, "--status", "PASS", "--reason", f"re-bind-{idx}")
                self.assertEqual(rc, 0, err)
                self.assertEqual(exportmod.gate_integrity(Run(run_dir))["status"], "PASS")

                ev_path = run_dir / rel
                data = read_json(ev_path)
                data["_tampered"] = idx
                write_json(ev_path, data)
                # Latched invalidation keeps kai final FAIL even on retry after forced ERC regeneration.
                self._assert_invalidated_everywhere(run_dir, f"after-ev-{idx}", rel, rerun_final=True)

        # (d) Legacy `gate.status == "PASS"` without `"bound"` is classified as LEGACY_UNBOUND (readable, never VERIFIED).
        run = Run(run_dir)
        run.meta["gate"] = {"status": "PASS", "reason": "legacy-pass", "at": core.now()}
        run.save()
        work_sch.write_text(work_sch.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        gi_legacy = exportmod.gate_integrity(Run(run_dir))
        self.assertEqual(gi_legacy["status"], "LEGACY_UNBOUND")
        self.assertFalse(gi_legacy["valid"])
        self.assertFalse(gi_legacy["invalidated"])
        self.assertIsNone(gi_legacy["bound"])
        self.assertIn("LEGACY_UNBOUND", Run(run_dir).gate_banner() or "")
        rc, _o, err = kai("export", run_dir, "pos", "--label", "after-legacy-unbound")
        self.assertEqual(rc, 0, err)
        man_leg = read_json(run_dir / "exports" / "after-legacy-unbound" / "manifest.json")
        self.assertEqual(man_leg["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertEqual(man_leg["gate"]["status"], "LEGACY_UNBOUND")
        self.assertTrue(any("LEGACY_UNBOUND" in r for r in man_leg["release_reasons"]), man_leg["release_reasons"])


# --------------------------------------------------------------------------
# 3. `kai export <run> jlcpcb` end-to-end on live KiCad 10
# --------------------------------------------------------------------------

@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class JlcpcbExportLiveTest(Phase3RunBase):
    def _export_jlcpcb(self, run_dir: Path, label: str, *extra: str, expect: int = 0) -> tuple[object, str, dict | None]:
        rc, out, err = kai("export", run_dir, "jlcpcb", "--label", label, *extra)
        self.assertEqual(rc, expect, err)
        man_path = run_dir / "exports" / label / "manifest.json"
        return out, err, read_json(man_path) if man_path.is_file() else None

    def test_origin_alignment_rotations_filtering_determinism_and_refusals(self):
        pro_aux = build_jlcpcb_project(self.root / "src-jlc-aux", use_aux=True)
        pro_abs = build_jlcpcb_project(self.root / "src-jlc-abs", use_aux=False)
        run_aux = self.start_run(pro_aux, "jlc-aux")
        run_abs = self.start_run(pro_abs, "jlc-abs")

        extents_by_mode = {}
        for mode, run_dir, expected_used in (
            ("aux", run_aux, "drill/place file origin"),
            ("abs", run_abs, "absolute"),
        ):
            with self.subTest(origin_mode=mode):
                out, err, man = self._export_jlcpcb(run_dir, f"jlc-{mode}")
                self.assertTrue(man["ok"], man["errors"])
                self.assertEqual(man["origin"]["used"], expected_used)
                self.assertEqual(man["jlcpcb"]["origin_mode"], expected_used)

                exp_dir = run_dir / "exports" / f"jlc-{mode}"
                gerber_dir = exp_dir / "gerbers"
                edge_gbr = next(gerber_dir.glob("*-Edge_Cuts.gbr"))
                ext = gerber_extents(edge_gbr)
                extents_by_mode[mode] = ext

                hits = drill_hits(gerber_dir)
                self.assertGreaterEqual(len(hits), 1)
                self.assertEqual(inside(hits, ext), [], (hits, ext))

                cpl_header, cpl_rows = parse_cpl_csv(exp_dir / "p-jlcpcb-cpl.csv")
                self.assertEqual(cpl_header, ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
                cpl_pts = [
                    (float(r["Mid X"].removesuffix("mm")), float(r["Mid Y"].removesuffix("mm")))
                    for r in cpl_rows.values()
                ]
                self.assertGreaterEqual(len(cpl_pts), 5)
                self.assertEqual(inside(cpl_pts, ext), [], (cpl_pts, ext))

        # Verify aux_axis_origin=(12.5, 8.25) actually shifted Gerber outline coordinates between modes.
        self.assertAlmostEqual(extents_by_mode["abs"][0] - extents_by_mode["aux"][0], 12.5, delta=0.05)

        # Detailed BOM, CPL, built-in rotation, exclusion, LCSC, staging-cleanup checks on run_aux.
        exp_aux = run_aux / "exports" / "jlc-aux"
        man = read_json(exp_aux / "manifest.json")
        jinfo = man["jlcpcb"]

        # Staging intermediates MUST be removed and absent from manifest outputs.
        self.assertFalse((exp_aux / "_raw-pos.csv").exists())
        self.assertFalse((exp_aux / "_raw-netlist.xml").exists())
        output_paths = [o["path"] for o in man["outputs"]]
        self.assertNotIn("_raw-pos.csv", output_paths)
        self.assertNotIn("_raw-netlist.xml", output_paths)

        # Exclusion accounting & BOM/CPL membership.
        self.assertEqual(jinfo["excluded_dnp"], ["R_DNP"])
        self.assertEqual(jinfo["excluded_from_bom"], ["R_NOBOM"])
        self.assertEqual(jinfo["excluded_from_pos_files"], ["R_NOPOS"])
        self.assertEqual(jinfo["excluded_from_board"], ["R_NOBRD"])
        self.assertEqual(jinfo["excluded_board_only"], ["FID1"])

        bom_header, bom_rows = parse_bom_csv(exp_aux / "p-jlcpcb-bom.csv")
        self.assertEqual(bom_header, ["Comment", "Designator", "Footprint", "LCSC Part #"])
        bom_by_ref = {r["Designator"]: r for r in bom_rows}
        self.assertEqual(set(bom_by_ref), {"R1", "Q1", "U1", "Q2", "U2", "R_NOPOS"})
        self.assertEqual(bom_by_ref["R1"]["LCSC Part #"], "C25804")
        self.assertEqual(bom_by_ref["Q1"]["LCSC Part #"], "C8545")
        self.assertEqual(bom_by_ref["U1"]["LCSC Part #"], "C6482")
        self.assertEqual(bom_by_ref["R_NOPOS"]["LCSC Part #"], "C23345")
        self.assertEqual(bom_by_ref["Q2"]["LCSC Part #"], "")
        self.assertEqual(bom_by_ref["U2"]["LCSC Part #"], "")
        self.assertEqual(set(jinfo["missing_lcsc_refs"]), {"Q2", "U2"})

        _cpl_hdr, cpl_rows = parse_cpl_csv(exp_aux / "p-jlcpcb-cpl.csv")
        self.assertEqual(set(cpl_rows), {"R1", "Q1", "U1", "Q2", "U2", "R_NOBOM"})
        self.assertEqual((cpl_rows["R1"]["Layer"], float(cpl_rows["R1"]["Rotation"])), ("Top", 90.0))
        self.assertEqual((cpl_rows["Q1"]["Layer"], float(cpl_rows["Q1"]["Rotation"])), ("Top", 180.0))
        self.assertEqual((cpl_rows["U1"]["Layer"], float(cpl_rows["U1"]["Rotation"])), ("Top", 0.0))
        self.assertEqual((cpl_rows["R_NOBOM"]["Layer"], float(cpl_rows["R_NOBOM"]["Rotation"])), ("Top", 0.0))

        # Unverified rotations: Q2 (Bottom built-in) and U2 (no matching rule) + stderr warning.
        unv_by_ref = {item["ref"]: item for item in jinfo["unverified_rotations"]}
        self.assertEqual(set(unv_by_ref), {"Q2", "U2"})
        self.assertEqual(unv_by_ref["Q2"]["reason"], "bottom_layer_builtin_rule")
        expected_q2_rot = exportmod._norm_deg((180.0 - unv_by_ref["Q2"]["raw_rotation"]) + 180.0)
        self.assertEqual(float(cpl_rows["Q2"]["Rotation"]), expected_q2_rot)
        self.assertEqual(cpl_rows["Q2"]["Layer"], "Bottom")
        self.assertEqual(unv_by_ref["U2"]["reason"], "no_matching_rule")
        self.assertEqual(float(cpl_rows["U2"]["Rotation"]), 45.0)

        # Deterministic gerber zip: sorted entries, fixed 2020-01-01 00:00:00 zip metadata,
        # matching archive contents (modulo kicad-cli's embedded CreationDate/date header lines),
        # and byte-identical SHA-256 when packaged from identical staging files.
        _out2, err2, man2 = self._export_jlcpcb(run_aux, "jlc-aux-repeat")
        self.assertIn("WARNING: JLCPCB CPL has 2 part(s) with unverified rotation(s)", err2)
        zip1 = exp_aux / "p-jlcpcb-gerbers.zip"
        zip2 = run_aux / "exports" / "jlc-aux-repeat" / "p-jlcpcb-gerbers.zip"
        with zipfile.ZipFile(zip1, "r") as zf1, zipfile.ZipFile(zip2, "r") as zf2:
            infos1, infos2 = zf1.infolist(), zf2.infolist()
            names1 = [i.filename for i in infos1]
            names2 = [i.filename for i in infos2]
            self.assertEqual(names1, sorted(names1))
            self.assertEqual(names1, names2)
            self.assertTrue(all(i.date_time == (2020, 1, 1, 0, 0, 0) for i in infos1 + infos2))
            self.assertTrue(any(n.endswith("-Edge_Cuts.gbr") for n in names1))
            self.assertTrue(any(n.endswith(".drl") for n in names1))
            strip_ts = lambda b: re.sub(
                rb"(?m)^(%TF\.CreationDate,.*\*%|G04 Created by KiCad.*\*|.*\"CreationDate\":.*|; DRILL file.*|; #@! TF\.CreationDate,.*)\r?$",
                b"",
                b,
            )
            for name in names1:
                self.assertEqual(strip_ts(zf1.read(name)), strip_ts(zf2.read(name)), name)

        # Packaging the exact same gerbers/ directory twice through _build_jlcpcb_bundle yields identical zip SHA-256.
        det_hashes = []
        for idx in (1, 2):
            stage = run_aux / "scratch" / f"det-zip-{idx}"
            (stage / "gerbers").mkdir(parents=True)
            for f in (exp_aux / "gerbers").iterdir():
                if f.is_file():
                    (stage / "gerbers" / f.name).write_bytes(f.read_bytes())
            # Provide minimal staging _raw-pos.csv and _raw-netlist.xml so _build_jlcpcb_bundle runs end-to-end.
            (stage / "_raw-pos.csv").write_text("Ref,Val,Package,PosX,PosY,Rot,Side\n", encoding="utf-8")
            (stage / "_raw-netlist.xml").write_text("<export><components/><nets/></export>", encoding="utf-8")
            exportmod._build_jlcpcb_bundle(Run(run_aux), stage, man["origin"], [], 120.0)
            det_hashes.append(sha256_file(stage / "p-jlcpcb-gerbers.zip"))
        self.assertEqual(det_hashes[0], det_hashes[1])

        # Custom --rotations scratch/rotations.json overriding built-in + explicit bottom_offset_deg.
        rot_file = run_aux / "scratch" / "rotations.json"
        write_json(
            rot_file,
            [
                {"pattern": r"^MySensor_LGA6$", "offset_deg": 90.0},
                {"pattern": r"^SOT-23$", "offset_deg": 180.0, "bottom_offset_deg": 90.0},
            ],
        )
        _out_c, err_c, man_c = self._export_jlcpcb(run_aux, "jlc-custom-rot", "--rotations", "scratch/rotations.json")
        self.assertTrue(man_c["ok"], man_c["errors"])
        self.assertEqual(man_c["jlcpcb"]["unverified_rotations"], [])
        self.assertNotIn("WARNING: JLCPCB CPL has", err_c)
        _, cpl_c = parse_cpl_csv(run_aux / "exports" / "jlc-custom-rot" / "p-jlcpcb-cpl.csv")
        self.assertEqual(float(cpl_c["U2"]["Rotation"]), 135.0)
        expected_q2_custom = exportmod._norm_deg((180.0 - unv_by_ref["Q2"]["raw_rotation"]) + 90.0)
        self.assertEqual(float(cpl_c["Q2"]["Rotation"]), expected_q2_custom)

        # Profile jlcpcb.rotations overrides built-in, and CLI --rotations beats profile.
        r = Run(run_aux)
        r.meta.setdefault("profile", {})["jlcpcb"] = {
            "rotations": [
                {"pattern": r"^MySensor_LGA6$", "offset_deg": 270.0},
                {"pattern": r"^R_0603_", "offset_deg": 90.0},
            ]
        }
        r.save()
        _out_p, _err_p, man_p = self._export_jlcpcb(run_aux, "jlc-prof-rot")
        self.assertEqual([x["ref"] for x in man_p["jlcpcb"]["unverified_rotations"]], ["Q2"])
        _, cpl_p = parse_cpl_csv(run_aux / "exports" / "jlc-prof-rot" / "p-jlcpcb-cpl.csv")
        self.assertEqual(float(cpl_p["R1"]["Rotation"]), 180.0)  # 90 raw + 90 profile
        self.assertEqual(float(cpl_p["U2"]["Rotation"]), 315.0)  # 45 raw + 270 profile

        _out_cp, _err_cp, man_cp = self._export_jlcpcb(
            run_aux, "jlc-cli-over-prof", "--rotations", "scratch/rotations.json"
        )
        self.assertEqual(man_cp["jlcpcb"]["unverified_rotations"], [])
        _, cpl_cp = parse_cpl_csv(run_aux / "exports" / "jlc-cli-over-prof" / "p-jlcpcb-cpl.csv")
        self.assertEqual(float(cpl_cp["U2"]["Rotation"]), 135.0)  # CLI (+90) wins over profile (+270)
        self.assertEqual(float(cpl_cp["R1"]["Rotation"]), 180.0)  # profile (+90) still beats builtin (+0)

        # Refusal tests: --rotations outside run and --rotations on non-jlcpcb kind (exit 2, nothing written).
        outside_rot = self.outside / "rot.json"
        write_json(outside_rot, [])
        before = snapshot(run_aux)
        rc, _o, err = kai("export", run_aux, "jlcpcb", "--label", "refused-outside", "--rotations", "../outside.json")
        self.assertEqual(rc, 2)
        self.assertIn("--rotations", err)
        self.assertFalse((run_aux / "exports" / "refused-outside").exists())

        rc, _o, err = kai("export", run_aux, "pos", "--label", "refused-non-jlc", "--rotations", "scratch/rotations.json")
        self.assertEqual(rc, 2)
        self.assertIn("only with `kai export <run> jlcpcb`", err)
        self.assertFalse((run_aux / "exports" / "refused-non-jlc").exists())
        self.assertEqual(
            {k: v for k, v in snapshot(run_aux).items() if not k.endswith(".kai-lock")},
            {k: v for k, v in before.items() if not k.endswith(".kai-lock")},
        )

    def test_jlcpcb_release_status_unverified_verified_and_invalidated(self):
        pro = build_clean_two_resistor_project(self.root / "src-jlc-rel", use_aux=True)
        run_dir = self.start_run(pro, "jlc-rel")

        # 1. Before gate/final -> UNVERIFIED EXPERIMENT.
        _o, err, man1 = self._export_jlcpcb(run_dir, "rel-01")
        self.assertEqual(man1["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertIn(BANNER, err)

        # 2. Real `kai erc` + review evidence -> hash-bound `kai gate --status PASS` -> real `kai final` -> VERIFIED!
        # Even though real `kai final` re-runs `run_erc(..., force=True)` (updating volatile "seconds"),
        # semantic ERC evidence hashing keeps the bound gate PASS valid.
        rc, _o, err = kai("erc", run_dir, "--force")
        self.assertEqual(rc, 0, err)
        # Missing deep-review evidence MUST refuse gate PASS.
        rc, _o, err = kai("gate", run_dir, "--status", "PASS", "--reason", "missing deep review")
        self.assertEqual(rc, 2)
        self.assertIn("analysis/deep_review.json", err)
        write_json(run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        write_json(run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(run_dir)),
            "verified": 0, "quarantined": [],
        })
        rc, _o, err = kai("gate", run_dir, "--status", "PASS", "--reason", "verified for jlcpcb")
        self.assertEqual(rc, 0, err)
        rc, fin_out, err = kai("final", run_dir)
        self.assertEqual(rc, 0, (fin_out, err))
        fin = read_json(run_dir / "reports" / "final.json")
        self.assertEqual(fin["verdict"]["status"], "PASS", fin["verdict"])

        _o, err, man2 = self._export_jlcpcb(run_dir, "rel-02")
        self.assertEqual(man2["release_status"], "VERIFIED", man2["release_reasons"])
        self.assertEqual(man2["release_reasons"], [])
        self.assertNotIn(BANNER, err)

        # 3. After schematic edit -> UNVERIFIED EXPERIMENT again (gate invalidated + work differs).
        work_sch = run_dir / "work" / "proj" / "p.kicad_sch"
        work_sch.write_text(work_sch.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        _o, err, man3 = self._export_jlcpcb(run_dir, "rel-03")
        self.assertEqual(man3["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertEqual(man3["gate"]["status"], "INVALIDATED")
        self.assertTrue(any("schematic gate PASS invalidated" in r for r in man3["release_reasons"]), man3["release_reasons"])
        self.assertIn(BANNER, err)


# --------------------------------------------------------------------------
# 4. Multi-variant shared intent recipe (Hotswap vs Solder)
# --------------------------------------------------------------------------

@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class MultiVariantSharedIntentLiveTest(Phase3RunBase):
    def _ensure_route_kernel(self) -> None:
        try:
            core.native_kernel("route")
        except core.NativeKernelError as exc:
            self.skipTest(f"registered native route kernel unavailable: {exc}")

    def _build_variant_project(
        self,
        root_dir: Path,
        *,
        r1_pos: tuple[float, float],
        r2_pos: tuple[float, float],
        pad_size: tuple[float, float],
        r1_pad_uuids: tuple[str, str],
        r2_pad_uuids: tuple[str, str],
        seed: int,
    ) -> Path:
        proj = root_dir / "proj"
        proj.mkdir(parents=True, exist_ok=True)
        root_u, s1, s2 = uid(seed + 1), uid(seed + 2), uid(seed + 3)
        sch = _sch_doc(
            root_u,
            [
                _sch_sym("R1", "10k", "Resistor_SMD:R_0603_1608Metric", s1, root_u, 50, 50, pin_seed=seed + 0x10),
                _sch_glabel("A", 50, 47.46, seed + 0x20),
                _sch_nc(50, 52.54, seed + 0x21),
                _sch_sym("R2", "10k", "Resistor_SMD:R_0603_1608Metric", s2, root_u, 80, 50, pin_seed=seed + 0x30),
                _sch_glabel("A", 80, 47.46, seed + 0x40),
                _sch_nc(80, 52.54, seed + 0x41),
            ],
        )
        nm = {"": 0, "A": 1}
        pcb = _pcb_doc(
            [
                _pcb_fp(
                    seed + 0x100, "R1", "10k", "Resistor_SMD:R_0603_1608Metric",
                    r1_pos[0], r1_pos[1], path=f"/{root_u}/{s1}",
                    pads=[("1", -0.8, 0.0, "A"), ("2", 0.8, 0.0, "")],
                    pad_size=pad_size, net_map=nm, pad_uuids=r1_pad_uuids,
                ),
                _pcb_fp(
                    seed + 0x200, "R2", "10k", "Resistor_SMD:R_0603_1608Metric",
                    r2_pos[0], r2_pos[1], path=f"/{root_u}/{s2}",
                    pads=[("1", -0.8, 0.0, "A"), ("2", 0.8, 0.0, "")],
                    pad_size=pad_size, net_map=nm, pad_uuids=r2_pad_uuids,
                ),
            ],
            nets=nm,
        )
        (proj / "p.kicad_pro").write_text(PRO_TEXT, encoding="utf-8")
        (proj / "p.kicad_sch").write_text(sch, encoding="utf-8")
        (proj / "p.kicad_pcb").write_text(pcb, encoding="utf-8")
        return proj / "p.kicad_pro"

    def test_hotswap_and_solder_share_portable_intent_without_cross_mutation(self):
        self._ensure_route_kernel()
        hs_p1, hs_p2 = uid(0x91001), uid(0x91002)
        hs_q1, hs_q2 = uid(0x91011), uid(0x91012)
        so_p1, so_p2 = uid(0x92001), uid(0x92002)
        so_q1, so_q2 = uid(0x92011), uid(0x92012)

        pro_hs = self._build_variant_project(
            self.root / "src-hotswap",
            r1_pos=(10.0, 10.0), r2_pos=(20.0, 14.0), pad_size=(1.1, 0.9),
            r1_pad_uuids=(hs_p1, hs_p2), r2_pad_uuids=(hs_q1, hs_q2), seed=0x91100,
        )
        pro_so = self._build_variant_project(
            self.root / "src-solder",
            r1_pos=(8.0, 20.0), r2_pos=(26.0, 20.0), pad_size=(0.6, 0.5),
            r1_pad_uuids=(so_p1, so_p2), r2_pad_uuids=(so_q1, so_q2), seed=0x92100,
        )
        run_hs = self.start_run(pro_hs, "hotswap")
        run_so = self.start_run(pro_so, "solder")
        for run_dir in (run_hs, run_so):
            rc_cls, _out_cls, err_cls = kai("classify", run_dir)
            self.assertEqual(rc_cls, 0, err_cls)

        # Portable intent recipe: strictly REF.PAD selectors, zero hashes/UUIDs/coordinates.
        portable_intent = {
            "schema": pcb_route_intent.INTENT_SCHEMA,
            "defaults": {"margin": 4.0, "pitch": 0.05, "layers": ["F.Cu"], "via": 0},
            "connections": [{"id": "sig-a", "start": "R1.1", "goal": "R2.1"}],
        }
        intent_text = json.dumps(portable_intent, indent=2) + "\n"
        self.assertNotIn("input_hashes", intent_text)
        for run_dir in (run_hs, run_so):
            dst = run_dir / "scratch" / "shared-intent.json"
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(intent_text, encoding="utf-8")

        # Route hotswap while verifying solder run tree receives ZERO modifications.
        solder_before = snapshot(run_so)
        rc_hs, rec_hs, err_hs = kai(
            "route", run_hs, "--engine", "grid", "--intent", "scratch/shared-intent.json", "--label", "shared"
        )
        self.assertEqual(rc_hs, 0, err_hs)
        self.assertEqual(snapshot(run_so), solder_before)

        # Route solder while verifying hotswap run tree receives ZERO modifications.
        hotswap_before = snapshot(run_hs)
        rc_so, rec_so, err_so = kai(
            "route", run_so, "--engine", "grid", "--intent", "scratch/shared-intent.json", "--label", "shared"
        )
        self.assertEqual(rc_so, 0, err_so)
        self.assertEqual(snapshot(run_hs), hotswap_before)

        for label, run_dir, rec, exp_start, exp_goal in (
            ("hotswap", run_hs, rec_hs, hs_p1, hs_q1),
            ("solder", run_so, rec_so, so_p1, so_q1),
        ):
            with self.subTest(variant=label):
                self.assertEqual(rec["engine"], "grid")
                self.assertEqual(rec["compiled_from"], "intent")
                self.assertTrue(rec["route"]["ok"], rec["route"])
                self.assertEqual(rec["route"]["jobs"][0]["status"], "routed")
                jobs_path = Path(rec["jobs_file"])
                self.assertTrue(jobs_path.is_file())
                compiled = read_json(jobs_path)
                pcb_route_spec.validate_jobs(compiled)
                self.assertEqual(
                    compiled["input_hashes"]["board"],
                    sha256_file(run_dir / "work" / "proj" / "p.kicad_pcb"),
                )
                self.assertEqual(compiled["jobs"][0]["start"]["item"].lower(), exp_start)
                self.assertEqual(compiled["jobs"][0]["goal"]["item"].lower(), exp_goal)

        jobs_hs = read_json(Path(rec_hs["jobs_file"]))
        jobs_so = read_json(Path(rec_so["jobs_file"]))
        self.assertNotEqual(jobs_hs["input_hashes"]["board"], jobs_so["input_hashes"]["board"])
        self.assertNotEqual(jobs_hs["jobs"][0]["start"]["item"], jobs_so["jobs"][0]["start"]["item"])
        self.assertNotEqual(jobs_hs["jobs"][0]["goal"]["item"], jobs_so["jobs"][0]["goal"]["item"])
        self.assertNotEqual(jobs_hs["jobs"][0]["region"], jobs_so["jobs"][0]["region"])


# --------------------------------------------------------------------------
# 5. doc/template sanity
# --------------------------------------------------------------------------

class TemplateSanityTest(unittest.TestCase):
    def test_skill_template_repo_paths_exist(self):
        skill_dir = REPO / "skills" / "kicad-verify-route"
        skill_md = skill_dir / "SKILL.md"
        self.assertTrue(skill_md.is_file(), f"missing SSOT entry skill: {skill_md}")
        text = skill_md.read_text(encoding="utf-8")
        self.assertNotIn("{{WORKBENCH}}", text)
        self.assertNotIn("<WORKBENCH>", text)
        expected_refs = (
            "runs.md",
            "schematic-review.md",
            "pcb-tools.md",
            "pcb-layout.md",
            "library.md",
            "source-apply.md",
            "profiles.md",
            "datasheets.md",
        )
        for ref in expected_refs:
            self.assertIn(f"references/{ref}", text)
            self.assertTrue((skill_dir / "references" / ref).is_file(), f"missing reference: {ref}")

        # Active docs and skill files must not recommend removed executable/script paths or cwd-only .\kai.ps1.
        dead_patterns = (
            r"\.venv\\Scripts\\pdftotext\.exe",
            r"scripts\\pcb_native\\build\.py",
            r"pwsh -NoProfile -File \.\\kai\.ps1",
        )
        for md in [*sorted((REPO / "docs").glob("*.md")), *sorted(skill_dir.rglob("*.md"))]:
            body = md.read_text(encoding="utf-8")
            for pat in dead_patterns:
                self.assertIsNone(re.search(pat, body), f"stale command pattern {pat!r} in {md}")


# --------------------------------------------------------------------------
# 6. Advisor-3 Phase 3 adversarial review regressions (all 8 P1 + 3 P2)
# --------------------------------------------------------------------------

@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class Phase3Advisor3RegressionTest(Phase3RunBase):
    def test_missing_sheet_refused_by_gate_and_release_status(self):
        pro = build_clean_two_resistor_project(self.root / "src-missing-sheet")
        run_dir = self.start_run(pro, "miss-sheet")
        work_sch = run_dir / "work" / "proj" / "p.kicad_sch"
        # Inject reference to a missing subsheet inside root schematic.
        sheet_form = (
            f'  (sheet (at 10 10) (size 10 10) (uuid "{uid(0xA1001)}") '
            f'(property "Sheetname" "Sub" (at 10 9 0) (effects (font (size 1.27 1.27)))) '
            f'(property "Sheetfile" "missing_sub.kicad_sch" (at 10 21 0) (effects (font (size 1.27 1.27)))))\n'
        )
        orig = work_sch.read_text(encoding="utf-8")
        work_sch.write_text(orig[:-2] + sheet_form + ")\n", encoding="utf-8")

        rc, _o, err = kai("gate", run_dir, "--status", "PASS", "--reason", "missing subsheet")
        self.assertEqual(rc, 2, err)
        self.assertIn("missing_sub.kicad_sch", err)

        # Even a legacy unbound PASS cannot export VERIFIED with a missing sheet.
        run = Run(run_dir)
        run.meta["gate"] = {"status": "PASS", "reason": "legacy", "at": core.now()}
        run.save()
        write_json(
            run.reports / "final.json",
            {"at": core.now(), "gate": run.meta["gate"], "work_files": exportmod.work_files(run),
             "verdict": {"status": "PASS", "reasons": [], "notes": []}},
        )
        run.journal("final", gate="PASS", verdict="PASS")
        rc, _o, err = kai("export", run_dir, "pos", "--label", "miss-exp")
        self.assertEqual(rc, 0, err)
        man = read_json(run_dir / "exports" / "miss-exp" / "manifest.json")
        self.assertEqual(man["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertTrue(any("missing_sub.kicad_sch" in r for r in man["release_reasons"]), man["release_reasons"])

    def test_single_line_setup_copper_only_plot_params_tht_and_unverified_rotation_release_gate(self):
        pro = build_clean_two_resistor_project(self.root / "src-adv-jlc", use_aux=True)
        # Put (setup ... (pcbplotparams (layerselection copper-only) (useauxorigin yes))) on ONE line,
        # add a THT footprint (must be excluded from SMT CPL) and an unmatched SMD footprint (forces UNVERIFIED).
        pcb_path = pro.with_suffix(".kicad_pcb")
        text = pcb_path.read_text(encoding="utf-8")
        one_line_setup = (
            '(setup (pad_to_mask_clearance 0) (aux_axis_origin 12.5 8.25) '
            '(pcbplotparams (layerselection 0x0000000_80000001) (useauxorigin yes) (usegerberattributes yes)))'
        )
        s_idx = text.index("(setup")
        # Find end of setup block.
        depth, end_idx = 0, s_idx
        while end_idx < len(text):
            depth += 1 if text[end_idx] == "(" else (-1 if text[end_idx] == ")" else 0)
            end_idx += 1
            if depth == 0:
                break
        text = text[:s_idx] + one_line_setup + text[end_idx:]
        # Add THT connector (board_only=False, attr through_hole) and unmatched custom SMD package on R1.
        tht_fp = (
            f'(footprint "Connector:PinHeader_1x02" (layer "F.Cu") (uuid "{uid(0xA2001)}") (at 30 10 0) '
            f'(attr through_hole) (property "Reference" "J1" (at 0 -1.4 0) (layer "F.SilkS") (uuid "{uid(0xA2002)}") {FONT}) '
            f'(property "Value" "HDR" (at 0 1.4 0) (layer "F.Fab") (uuid "{uid(0xA2003)}") {FONT}) '
            f'(pad "1" thru_hole circle (at 0 0) (size 1.5 1.5) (drill 0.8) (layers "*.Cu" "*.Mask") (uuid "{uid(0xA2004)}")))'
        )
        text = text[:-2] + "\n" + tht_fp + "\n)\n"
        pcb_path.write_text(text, encoding="utf-8")

        run_dir = self.start_run(pro, "adv-jlc")
        self.assertEqual(exportmod.board_origin(run_dir / "work" / "proj" / "p.kicad_pcb")["use_aux_origin"], True)
        self.assertEqual(exportmod.board_origin(run_dir / "work" / "proj" / "p.kicad_pcb")["aux_axis_origin"], [12.5, 8.25])

        rc, _o, err = kai("export", run_dir, "jlcpcb", "--label", "jlc-oneline")
        self.assertEqual(rc, 0, err)
        exp_dir = run_dir / "exports" / "jlc-oneline"
        man = read_json(exp_dir / "manifest.json")
        self.assertTrue(man["ok"], man["errors"])
        self.assertEqual(man["origin"]["used"], "drill/place file origin")
        # Copper-only board plot params still exported Edge.Cuts, F.Mask, B.Mask!
        gnames = [p.name for p in (exp_dir / "gerbers").iterdir()]
        self.assertTrue(any("Edge_Cuts" in n for n in gnames), gnames)
        self.assertTrue(any("F_Mask" in n for n in gnames), gnames)
        self.assertTrue(any("B_Mask" in n for n in gnames), gnames)
        # Coordinates aligned with aux origin across Gerber, drill, and SMT CPL; THT J1 excluded from SMT CPL.
        ext = gerber_extents(next((exp_dir / "gerbers").glob("*-Edge_Cuts.gbr")))
        self.assertEqual(inside(drill_hits(exp_dir / "gerbers"), ext), [])
        _, cpl = parse_cpl_csv(exp_dir / "p-jlcpcb-cpl.csv")
        self.assertNotIn("J1", cpl)
        self.assertEqual(set(cpl), {"R1", "R2"})
        pts = [(float(r["Mid X"].removesuffix("mm")), float(r["Mid Y"].removesuffix("mm"))) for r in cpl.values()]
        self.assertEqual(inside(pts, ext), [], (pts, ext))

        # Unverified rotation prevents VERIFIED even when gate PASS + final PASS.
        pro2 = build_clean_two_resistor_project(self.root / "src-adv-unv")
        for suffix in (".kicad_sch", ".kicad_pcb"):
            p = pro2.with_suffix(suffix)
            p.write_text(p.read_text(encoding="utf-8").replace("Resistor_SMD:R_0603_1608Metric", "CustomLib:CustomPkg_X1", 1), encoding="utf-8")
        run2 = self.start_run(pro2, "adv-unv")
        self.assertEqual(kai("erc", run2, "--force")[0], 0)
        write_json(run2 / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        write_json(run2 / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(run2)),
            "verified": 0, "quarantined": [],
        })
        self.assertEqual(kai("gate", run2, "--status", "PASS", "--reason", "ok")[0], 0)
        self.assertEqual(kai("final", run2)[0], 0)
        rc, _o, err = kai("export", run2, "jlcpcb", "--label", "unv-rot")
        self.assertEqual(rc, 0, err)
        m_unv = read_json(run2 / "exports" / "unv-rot" / "manifest.json")
        self.assertTrue(m_unv["ok"])
        self.assertEqual(m_unv["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertTrue(any("unverified rotation" in r for r in m_unv["release_reasons"]), m_unv["release_reasons"])
        # Pinning via --rotations makes it VERIFIED!
        write_json(run2 / "scratch" / "rot.json", [{"pattern": r"^CustomPkg_X1$", "offset_deg": 0.0}])
        rc, _o, err = kai("export", run2, "jlcpcb", "--label", "pin-rot", "--rotations", "scratch/rot.json")
        self.assertEqual(rc, 0, err)
        m_pin = read_json(run2 / "exports" / "pin-rot" / "manifest.json")
        self.assertEqual(m_pin["release_status"], "VERIFIED", m_pin["release_reasons"])

    def test_gate_final_no_verdict_reversal_erc_settings_malformed_bound_and_report_consistency(self):
        pro = build_clean_two_resistor_project(self.root / "src-adv-gate")
        run_dir = self.start_run(pro, "adv-gate")

        # (a) Recording PASS BEFORE kai erc / deep review is refused (fail-closed), and tampering after PASS
        # latches INVALIDATED across repeated kai final and kai report calls.
        rc_pre, _o, err_pre = kai("gate", run_dir, "--status", "PASS", "--reason", "premature")
        self.assertEqual(rc_pre, 2)
        self.assertIn("missing", err_pre)
        self.assertEqual(kai("erc", run_dir, "--force")[0], 0)
        write_json(run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        write_json(run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(run_dir)),
            "verified": 0, "quarantined": [],
        })
        self.assertEqual(kai("gate", run_dir, "--status", "PASS", "--reason", "bound-v1")[0], 0)
        write_json(run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": [], "tampered": True})
        self.assertEqual(kai("final", run_dir)[0], 1)
        self.assertEqual(kai("final", run_dir)[0], 1)
        # kai report MUST show INVALIDATED in both Gate and Final verdict sections (never PASS).
        self.assertEqual(kai("report", run_dir)[0], 0)
        rpt = (run_dir / "reports" / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("**Schematic gate: INVALIDATED**", rpt)
        self.assertIn("schematic gate is separate: INVALIDATED", rpt)
        self.assertNotIn("schematic gate is separate: PASS)", rpt)

        # (b) Changing .kicad_pro ERC settings invalidates PASS immediately before ERC re-runs.
        self.assertEqual(kai("erc", run_dir, "--force")[0], 0)
        # Tampered deep_review.json still blocks PASS until review-merge refreshes provenance.
        self.assertEqual(kai("gate", run_dir, "--status", "PASS", "--reason", "stale after tamper")[0], 2)
        write_json(run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        write_json(run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(run_dir)),
            "verified": 0, "quarantined": [],
        })
        self.assertEqual(kai("gate", run_dir, "--status", "PASS", "--reason", "after erc")[0], 0)
        self.assertEqual(exportmod.gate_integrity(Run(run_dir))["status"], "PASS")
        pro_work = run_dir / "work" / "proj" / "p.kicad_pro"
        pdata = read_json(pro_work)
        pdata["erc"] = {"rule_severities": {"label_dangling": "ignore"}}
        write_json(pro_work, pdata)
        gi_cfg = exportmod.gate_integrity(Run(run_dir))
        self.assertEqual(gi_cfg["status"], "INVALIDATED", gi_cfg)
        self.assertTrue(any("project ERC settings changed" in r for r in gi_cfg["reasons"]), gi_cfg["reasons"])

        # (c) Malformed gate.bound payloads fail closed (never legacy PASS, never AttributeError).
        for bad_bound in ("bad", [], 42, {"schematic_sheets": "bad", "evidence": {}},
                          {"schematic_sheets": {"proj/p.kicad_sch": None}, "evidence": {}},
                          {"schematic_sheets": {}, "evidence": {}}):
            with self.subTest(bad_bound=bad_bound):
                r = Run(run_dir)
                r.meta["gate"] = {"status": "PASS", "reason": "x", "at": core.now(), "bound": bad_bound}
                r.save()
                gi_bad = exportmod.gate_integrity(Run(run_dir))
                self.assertEqual(gi_bad["status"], "INVALIDATED", gi_bad)
                self.assertTrue(gi_bad["invalidated"])
                self.assertFalse(gi_bad["valid"])

    def test_edit_sheet_confinement_copied_dirs_first_sch_and_strict_erc_blocking(self):
        pro = build_clean_two_resistor_project(self.root / "src-adv-edit")
        run_dir = self.start_run(pro, "adv-edit")

        # (a) Subsheet placed inside scratch/edit/<label>/ but outside copied_dirs (["proj"]) MUST be blocked
        # AND must NOT invoke acceptance_gate / kicad-cli DRC!
        rc, prep, err = kai("edit", run_dir, "e-escape", "--prepare")
        self.assertEqual(rc, 0, err)
        edit_root = Path(prep["edit_copy"])
        (edit_root / "shared.kicad_sch").write_text(_sch_doc(uid(0xA3001), []), encoding="utf-8")
        csch = edit_root / "proj" / "p.kicad_sch"
        sheet_ref = (
            f'  (sheet (at 10 10) (size 10 10) (uuid "{uid(0xA3002)}") '
            f'(property "Sheetname" "Shared" (at 10 9 0) (effects (font (size 1.27 1.27)))) '
            f'(property "Sheetfile" "../shared.kicad_sch" (at 10 21 0) (effects (font (size 1.27 1.27)))))\n'
        )
        csch.write_text(csch.read_text(encoding="utf-8")[:-2] + sheet_ref + ")\n", encoding="utf-8")
        from kai import edit as editmod
        with mock.patch.object(editmod, "acceptance_gate", side_effect=AssertionError("must not call DRC")) as mock_ag:
            rc, _o, err = kai("edit", run_dir, "e-escape", "--check")
        self.assertEqual(rc, 0, err)
        mock_ag.assert_not_called()
        rep_esc = read_json(run_dir / "reports" / "edit-e-escape.json")
        self.assertTrue(rep_esc["acceptance"]["blocking"])
        self.assertIn("outside copied_dirs", rep_esc["acceptance"]["blocking"][0])
        rc, _o, err = kai("edit", run_dir, "e-escape", "--apply", "--reason", "try escape")
        self.assertEqual(rc, 2)

        # (b) Adding a dangling label on a PCB-backed project raises ERC 0 -> 1 -> --strict blocks!
        rc, prep2, err = kai("edit", run_dir, "e-erc-err", "--prepare")
        self.assertEqual(rc, 0, err)
        csch2 = Path(prep2["edit_copy"]) / "proj" / "p.kicad_sch"
        dangling = f'  (label "DANGLING_NET" (at 10 10 0) (effects (font (size 1.27 1.27))) (uuid "{uid(0xA3010)}"))\n'
        csch2.write_text(csch2.read_text(encoding="utf-8")[:-2] + dangling + ")\n", encoding="utf-8")
        rc, _o, err = kai("edit", run_dir, "e-erc-err", "--check", "--strict")
        self.assertEqual(rc, 0, err)
        rep_erc = read_json(run_dir / "reports" / "edit-e-erc-err.json")
        self.assertGreater(rep_erc["erc"]["copy"]["errors"], rep_erc["erc"]["work"]["errors"])
        self.assertTrue(any("strict manual erc" in b for b in rep_erc["acceptance"]["blocking"]), rep_erc["acceptance"]["blocking"])
        rc, _o, err = kai("edit", run_dir, "e-erc-err", "--apply", "--strict", "--reason", "try strict erc err")
        self.assertEqual(rc, 2)
        self.assertIn("strict manual erc", err)

        # (c) Adding a project's FIRST root schematic (work/ had no .kicad_sch) runs ERC & diff.
        pro_nosch = build_clean_two_resistor_project(self.root / "src-first-sch")
        orig_sch_text = pro_nosch.with_suffix(".kicad_sch").read_text(encoding="utf-8")
        pro_nosch.with_suffix(".kicad_sch").unlink()
        run_nosch = self.start_run(pro_nosch, "first-sch")
        rc, prep3, err = kai("edit", run_nosch, "add-root", "--prepare")
        self.assertEqual(rc, 0, err)
        (Path(prep3["edit_copy"]) / "proj" / "p.kicad_sch").write_text(orig_sch_text, encoding="utf-8")
        rc, _o, err = kai("edit", run_nosch, "add-root", "--check")
        self.assertEqual(rc, 0, err)
        rep_first = read_json(run_nosch / "reports" / "edit-add-root.json")
        self.assertTrue(rep_first["schematic_changed"])
        self.assertIn("erc", rep_first)
        self.assertIn("schematic_diff", rep_first)
        self.assertEqual(set(rep_first["schematic_diff"]["components_added"]), {"R1", "R2"})

    def test_jlcpcb_mid_export_exception_writes_manifest_and_cleans_staging(self):
        pro = build_clean_two_resistor_project(self.root / "src-adv-err")
        run_dir = self.start_run(pro, "adv-err")

        # (a) OSError injected during drill step still writes manifest.json with ok=False and UNVERIFIED EXPERIMENT.
        real_exec = exportmod.execute
        calls = {"n": 0}

        def flaky_execute(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated disk failure on drill")
            return real_exec(*a, **kw)

        with mock.patch.object(exportmod, "execute", flaky_execute):
            rc, _o, err = kai("export", run_dir, "jlcpcb", "--label", "mid-err")
        self.assertNotEqual(rc, 0)
        exp_dir = run_dir / "exports" / "mid-err"
        self.assertTrue((exp_dir / "manifest.json").is_file())
        man = read_json(exp_dir / "manifest.json")
        self.assertFalse(man["ok"])
        self.assertEqual(man["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertTrue(any("simulated disk failure" in e for e in man["errors"]), man["errors"])
        self.assertFalse((exp_dir / "_raw-pos.csv").exists())
        self.assertFalse((exp_dir / "_raw-netlist.xml").exists())

        # (b) Packaging failure cleans up raw staging files and marks UNVERIFIED EXPERIMENT.
        with mock.patch.object(exportmod, "_build_jlcpcb_bundle", side_effect=ValueError("simulated bundle error")):
            rc, _o, err = kai("export", run_dir, "jlcpcb", "--label", "pkg-err")
        self.assertNotEqual(rc, 0)
        exp_pkg = run_dir / "exports" / "pkg-err"
        man_pkg = read_json(exp_pkg / "manifest.json")
        self.assertFalse(man_pkg["ok"])
        self.assertEqual(man_pkg["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertFalse((exp_pkg / "_raw-pos.csv").exists())
        self.assertFalse((exp_pkg / "_raw-netlist.xml").exists())


# --------------------------------------------------------------------------
# 7. JLCPCB rotation table audit, XY center offsets, and asymmetric origin safeguard
# --------------------------------------------------------------------------

class JlcpcbRotationAndXyOffsetUnitTest(unittest.TestCase):
    def test_builtin_rotation_rules_for_top_and_bottom_polar_packages(self):
        rules = exportmod._validate_rotation_rules(list(exportmod.DEFAULT_JLCPCB_ROTATIONS), "builtin")

        def compute(fpid: str, layer: str, raw_rot: float) -> tuple[float | None, float]:
            short = fpid.split(":", 1)[1] if ":" in fpid else fpid
            rule = exportmod._match_rotation(fpid, short, rules)
            if rule is None:
                return None, exportmod._norm_deg((180.0 - raw_rot) if layer == "Bottom" else raw_rot)
            if layer == "Bottom":
                out = exportmod._norm_deg((180.0 - raw_rot) + rule["bottom_offset_deg"])
            else:
                out = exportmod._norm_deg(raw_rot + rule["offset_deg"])
            return rule["offset_deg"], out

        # (fpid, layer, raw_rot, expected_offset, expected_cpl_rot)
        cases = [
            # Passives (0 deg)
            ("Resistor_SMD:R_0603_1608Metric", "Top", 90.0, 0.0, 90.0),
            ("Capacitor_SMD:C_0402_1005Metric", "Bottom", 90.0, 0.0, 90.0),
            # 2-pin SMD diodes & LEDs: Pin 1 (Cathode) is already at -X in KiCad 10 -> 0 deg offset!
            ("Diode_SMD:D_SOD-123", "Top", 0.0, 0.0, 0.0),
            ("Diode_SMD:D_SOD-123", "Top", 90.0, 0.0, 90.0),
            ("Diode_SMD:D_SOD-123", "Bottom", 90.0, 0.0, 90.0),       # MAY65H verified (NOT 270!)
            ("Diode_SMD:D_SOD-123F", "Bottom", 90.0, 0.0, 90.0),
            ("Diode_SMD:D_SOD-323", "Bottom", 180.0, 0.0, 0.0),
            ("Diode_SMD:D_SOD-323F", "Top", 270.0, 0.0, 270.0),
            ("Diode_SMD:D_SOD-523", "Top", 180.0, 0.0, 180.0),
            ("Diode_SMD:D_SMA", "Bottom", 90.0, 0.0, 90.0),
            ("Diode_SMD:D_SMB", "Top", 0.0, 0.0, 0.0),
            ("Diode_SMD:D_SMC", "Top", 0.0, 0.0, 0.0),
            ("Diode_SMD:D_MiniMELF", "Top", 0.0, 0.0, 0.0),
            ("LED_SMD:LED_0402_1005Metric", "Top", 0.0, 0.0, 0.0),
            ("LED_SMD:LED_0603_1608Metric", "Bottom", 90.0, 0.0, 90.0),
            ("LED_SMD:LED_0805_2012Metric", "Top", 90.0, 0.0, 90.0),
            ("LED_SMD:LED_0805_2012Metric", "Bottom", 90.0, 0.0, 90.0),  # MAY65H verified (NOT 270!)
            ("LED_SMD:LED_1206_3216Metric", "Top", 180.0, 0.0, 180.0),
            # Polarized caps & SOT-23/223/323/353/363/143/89 (180 deg)
            ("Capacitor_Tantalum_SMD:CP_EIA-3216-18_Kemet-A", "Top", 0.0, 180.0, 180.0),
            ("Package_TO_SOT_SMD:SOT-23", "Top", 0.0, 180.0, 180.0),
            ("Package_TO_SOT_SMD:SOT-23", "Bottom", 180.0, 180.0, 180.0),
            ("Package_TO_SOT_SMD:SOT-23-5", "Top", 90.0, 180.0, 270.0),
            ("Package_TO_SOT_SMD:SOT-23-6", "Bottom", 90.0, 180.0, 270.0),
            ("Package_TO_SOT_SMD:TSOT-23-5", "Top", 0.0, 180.0, 180.0),
            ("Diode_SMD:D_SOT-23_ANK", "Top", 0.0, 180.0, 180.0),
            ("Package_TO_SOT_SMD:SOT-223-3_TabPin2", "Top", 0.0, 180.0, 180.0),
            ("Package_TO_SOT_SMD:SOT-323_SC-70", "Top", 0.0, 180.0, 180.0),
            ("Package_TO_SOT_SMD:SOT-353_SC-70-5", "Top", 0.0, 180.0, 180.0),
            ("Package_TO_SOT_SMD:SOT-363_SC-70-6", "Bottom", 0.0, 180.0, 0.0),
            ("Package_TO_SOT_SMD:SOT-89-3", "Top", 0.0, 180.0, 180.0),
            # Dual/quad-row ICs including SOT-583-8, SOT-563, MSOP-10, LQFP-48 (270 deg)
            ("Package_TO_SOT_SMD:SOT-583-8", "Top", 0.0, 270.0, 270.0),
            ("Package_TO_SOT_SMD:SOT-583-8", "Bottom", 180.0, 270.0, 270.0),  # MAY65H TPS2116DRLR verified!
            ("Package_TO_SOT_SMD:SOT-563", "Top", 0.0, 270.0, 270.0),
            ("Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "Top", 0.0, 270.0, 270.0),
            ("Package_SO:MSOP-10_3x3mm_P0.5mm", "Top", 0.0, 270.0, 270.0),
            ("Package_SO:MSOP-10_3x3mm_P0.5mm", "Bottom", 180.0, 270.0, 270.0),
            ("Package_SO:TSSOP-14_4.4x5mm_P0.65mm", "Top", 90.0, 270.0, 0.0),
            ("Package_SO:HTSSOP-16-1EP_4.4x5mm_P0.65mm", "Top", 0.0, 270.0, 270.0),
            ("Package_SO:SSOP-16_3.9x4.9mm_P0.635mm", "Top", 0.0, 270.0, 270.0),
            ("Package_SO:VSSOP-8_2.3x2mm_P0.5mm", "Top", 0.0, 270.0, 270.0),
            ("Package_SO:SOP-8_3.76x4.96mm_P1.27mm", "Top", 0.0, 270.0, 270.0),
            ("Package_QFP:LQFP-48_7x7mm_P0.5mm", "Top", 0.0, 270.0, 270.0),
            ("Package_QFP:LQFP-48_7x7mm_P0.5mm", "Bottom", 90.0, 270.0, 0.0),
            ("Package_QFP:TQFP-32_7x7mm_P0.8mm", "Top", 0.0, 270.0, 270.0),
            ("Package_DFN_QFN:QFN-24-1EP_4x4mm_P0.5mm_EP2.6x2.6mm", "Top", 0.0, 270.0, 270.0),
            ("Package_DFN_QFN:WQFN-24-1EP_4x4mm_P0.5mm", "Top", 0.0, 270.0, 270.0),
            ("Package_DFN_QFN:DFN-8-1EP_3x2mm_P0.5mm", "Top", 0.0, 270.0, 270.0),
            ("Package_DFN_QFN:UDFN-10_2.5x1mm_P0.5mm", "Top", 0.0, 270.0, 270.0),
            # Unmatched special cases stay unmatched (flagged)
            ("Package_SO:SOP-4_4.4x2.6mm_P1.27mm", "Top", 0.0, None, 0.0),
            ("Connector_USB:HRO-TYPE-C-31-M-12", "Bottom", 180.0, None, 0.0),
        ]
        for fpid, layer, raw_rot, exp_off, exp_out in cases:
            with self.subTest(fpid=fpid, layer=layer, raw_rot=raw_rot):
                got_off, got_out = compute(fpid, layer, raw_rot)
                self.assertEqual(got_off, exp_off)
                self.assertEqual(got_out, exp_out)

    def test_xy_offset_transform_all_orientations_top_and_bottom_plus_validation(self):
        dx, dy = 1.5, -5.095
        expected = {
            ("Top", 0.0): (1.5, -5.095),
            ("Top", 90.0): (5.095, 1.5),
            ("Top", 180.0): (-1.5, 5.095),
            ("Top", 270.0): (-5.095, -1.5),
            ("Bottom", 0.0): (1.5, 5.095),
            ("Bottom", 90.0): (-5.095, 1.5),
            ("Bottom", 180.0): (-1.5, -5.095),
            ("Bottom", 270.0): (5.095, -1.5),
        }
        for (layer, rot), (exp_dx, exp_dy) in expected.items():
            with self.subTest(layer=layer, rot=rot):
                out_x, out_y, got_dx, got_dy = exportmod._apply_jlcpcb_xy_offset(10.0, -83.685, rot, layer, dx, dy)
                self.assertAlmostEqual(got_dx, exp_dx, places=4)
                self.assertAlmostEqual(got_dy, exp_dy, places=4)
                self.assertAlmostEqual(out_x, 10.0 + exp_dx, places=4)
                self.assertAlmostEqual(out_y, -83.685 + exp_dy, places=4)
                # Inverse round-trip: convert CPL delta back to KiCad board-space delta (Y-down)
                sugg = exportmod._suggest_jlcpcb_local_offset([10.0, 83.685], [10.0 + got_dx, 83.685 - got_dy], rot, layer)
                self.assertAlmostEqual(sugg[0], dx, places=4)
                self.assertAlmostEqual(sugg[1], dy, places=4)

        # Backwards compatibility + strict validation of offset_x_mm / offset_y_mm.
        legacy_list = exportmod._validate_rotation_rules([{"pattern": "^X$", "offset_deg": 90}], "test")
        self.assertEqual((legacy_list[0]["offset_x_mm"], legacy_list[0]["offset_y_mm"], legacy_list[0]["explicit_xy"]), (0.0, 0.0, False))
        legacy_map = exportmod._validate_rotation_rules({"^X$": 90}, "test")
        self.assertEqual((legacy_map[0]["offset_x_mm"], legacy_map[0]["offset_y_mm"], legacy_map[0]["explicit_xy"]), (0.0, 0.0, False))
        ext_rule = exportmod._validate_rotation_rules(
            [{"pattern": "^HRO$", "offset_deg": 0, "offset_x_mm": 0.0, "offset_y_mm": -5.095}], "test"
        )
        self.assertEqual((ext_rule[0]["offset_x_mm"], ext_rule[0]["offset_y_mm"], ext_rule[0]["explicit_xy"]), (0.0, -5.095, True))
        zero_explicit = exportmod._validate_rotation_rules(
            [{"pattern": "^HRO$", "offset_deg": 0, "offset_x_mm": 0.0, "offset_y_mm": 0.0}], "test"
        )
        self.assertTrue(zero_explicit[0]["explicit_xy"])
        for bad in (
            [{"pattern": "^X$", "offset_deg": 0, "offset_x_mm": True}],
            [{"pattern": "^X$", "offset_deg": 0, "offset_y_mm": float("nan")}],
            [{"pattern": "^X$", "offset_deg": 0, "offset_x_mm": "1.0"}],
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                exportmod._validate_rotation_rules(bad, "test")


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class JlcpcbPolarAndXyOffsetLiveTest(Phase3RunBase):
    def test_top_and_bottom_polar_packages_live_kicad10(self):
        """Live KiCad 10 export verifying Top & Bottom rotations for D_SOD-123, LED_0805, SOT-23, SOT-583-8, MSOP-10, LQFP-48."""
        proj = self.root / "src-polar" / "proj"
        proj.mkdir(parents=True, exist_ok=True)
        root_u = uid(0xB1000)
        parts = [
            # (ref, fpid, layer, rot, x, y, expected_cpl_rot)
            ("D1", "Diode_SMD:D_SOD-123", "F.Cu", 90.0, 6.0, 6.0, 90.0),
            ("D2", "Diode_SMD:D_SOD-123", "B.Cu", 90.0, 12.0, 6.0, 90.0),
            ("LED1", "LED_SMD:LED_0805_2012Metric", "F.Cu", 0.0, 18.0, 6.0, 0.0),
            ("LED2", "LED_SMD:LED_0805_2012Metric", "B.Cu", 90.0, 24.0, 6.0, 90.0),
            ("Q1", "Package_TO_SOT_SMD:SOT-23", "F.Cu", 0.0, 6.0, 14.0, 180.0),
            ("Q2", "Package_TO_SOT_SMD:SOT-23", "B.Cu", 180.0, 12.0, 14.0, 180.0),
            ("U1", "Package_TO_SOT_SMD:SOT-583-8", "F.Cu", 0.0, 18.0, 14.0, 270.0),
            ("U2", "Package_TO_SOT_SMD:SOT-583-8", "B.Cu", 180.0, 24.0, 14.0, 270.0),
            ("U3", "Package_SO:MSOP-10_3x3mm_P0.5mm", "F.Cu", 0.0, 6.0, 22.0, 270.0),
            ("U4", "Package_SO:MSOP-10_3x3mm_P0.5mm", "B.Cu", 180.0, 12.0, 22.0, 270.0),
            ("U5", "Package_QFP:LQFP-48_7x7mm_P0.5mm", "F.Cu", 90.0, 20.0, 22.0, 0.0),
            ("U6", "Package_QFP:LQFP-48_7x7mm_P0.5mm", "B.Cu", 90.0, 30.0, 22.0, 0.0),
        ]
        sch_items = []
        pcb_items = []
        nm = {"": 0}
        for i, (ref, fpid, layer, rot, x, y, _exp) in enumerate(parts):
            su = uid(0xB1100 + i)
            sx, sy = 30 + (i % 6) * 20, 30 + (i // 6) * 30
            sch_items.extend([
                _sch_sym(ref, "VAL", fpid, su, root_u, sx, sy, pin_seed=0xB2000 + i * 4),
                _sch_nc(sx, sy - 2.54, 0xB3000 + i * 2),
                _sch_nc(sx, sy + 2.54, 0xB3001 + i * 2),
            ])
            pcb_items.append(
                _pcb_fp(0xB4000 + i * 0x20, ref, "VAL", fpid, x, y, rot=rot, layer=layer,
                        path=f"/{root_u}/{su}", pads=[("1", -0.8, 0.0, ""), ("2", 0.8, 0.0, "")], net_map=nm)
            )
        (proj / "p.kicad_pro").write_text(PRO_TEXT, encoding="utf-8")
        (proj / "p.kicad_sch").write_text(_sch_doc(root_u, sch_items), encoding="utf-8")
        (proj / "p.kicad_pcb").write_text(_pcb_doc(pcb_items, nets=nm, use_aux=False), encoding="utf-8")

        run_dir = self.start_run(proj / "p.kicad_pro", "polar-live")
        rc, _o, err = kai("export", run_dir, "jlcpcb", "--label", "polar-01")
        self.assertEqual(rc, 0, err)
        exp_dir = run_dir / "exports" / "polar-01"
        man = read_json(exp_dir / "manifest.json")
        self.assertTrue(man["ok"], man["errors"])
        self.assertEqual(man["jlcpcb"]["unverified_positions"], [])
        _, cpl = parse_cpl_csv(exp_dir / "p-jlcpcb-cpl.csv")
        for ref, _fpid, layer, _rot, _x, _y, exp_rot in parts:
            with self.subTest(ref=ref, layer=layer):
                self.assertEqual(cpl[ref]["Layer"], "Bottom" if layer == "B.Cu" else "Top")
                self.assertEqual(float(cpl[ref]["Rotation"]), exp_rot)
        # All Top parts verified; all Bottom parts matched builtin (none fell into no_matching_rule!).
        unv_reasons = {item["ref"]: item["reason"] for item in man["jlcpcb"]["unverified_rotations"]}
        self.assertEqual(set(unv_reasons), {"D2", "LED2", "Q2", "U2", "U4", "U6"})
        self.assertTrue(all(r == "bottom_layer_builtin_rule" for r in unv_reasons.values()), unv_reasons)

    def test_asymmetric_origin_auto_detection_xy_offset_all_rotations_and_verified_release(self):
        """Live KiCad 10 test for asymmetric USB-C connector (HRO-TYPE-C-31-M-12) across 0/90/180/270 x Top/Bottom."""
        proj = self.root / "src-asym" / "proj"
        proj.mkdir(parents=True, exist_ok=True)
        root_u = uid(0xC1000)
        # Local pad center in KiCad coords = (0.0, +5.095) -> CPL local Y-up offset = (0.0, -5.095).
        # Use a 2-pad footprint with pads at (-1.0, 5.095) and (+1.0, 5.095) on F.Cu; on B.Cu KiCad flips Y at rot=0
        # so pads placed at (-1.0, -5.095) and (+1.0, -5.095) match a real KiCad Flip(False) rotated to `rot`!
        # Even better: build the board with real pcbnew `Flip(False)` via a helper, OR place pads directly with exact
        # KiCad B.Cu coordinates! Let's use real KiCad `pcbnew` to create the exact flipped footprints!
        dx_k, dy_k = 1.5, 5.095
        dx_cpl, dy_cpl = dx_k, -dy_k  # (1.5, -5.095) in CPL local Y-up frame!
        placements = [
            ("J_F0", "F.Cu", 0.0, 15.0, 15.0),
            ("J_F90", "F.Cu", 90.0, 35.0, 15.0),
            ("J_F180", "F.Cu", 180.0, 55.0, 15.0),
            ("J_F270", "F.Cu", 270.0, 75.0, 15.0),
            ("J_B0", "B.Cu", 0.0, 15.0, 45.0),
            ("J_B90", "B.Cu", 90.0, 35.0, 45.0),
            ("J_B180", "B.Cu", 180.0, 55.0, 45.0),
            ("J_B270", "B.Cu", 270.0, 75.0, 45.0),
        ]
        sch_items = []
        pcb_items = []
        nm = {"": 0}
        for i, (ref, layer, rot, x, y) in enumerate(placements):
            su = uid(0xC1100 + i)
            sx, sy = 30 + (i % 4) * 20, 30 + (i // 4) * 30
            sch_items.extend([
                _sch_sym(ref, "USB_C", "Connector_USB:HRO-TYPE-C-31-M-12", su, root_u, sx, sy, pin_seed=0xC2000 + i * 4),
                _sch_nc(sx, sy - 2.54, 0xC3000 + i * 2),
                _sch_nc(sx, sy + 2.54, 0xC3001 + i * 2),
            ])
            n1 = f"unconnected-({ref}-Pad1)"
            n2 = f"unconnected-({ref}-Pad2)"
            nm[n1] = len(nm)
            nm[n2] = len(nm)
            # In KiCad .kicad_pcb S-expr, pad local (at px py) on B.Cu is already mirrored in Y vs F.Cu at rot=0.
            pad_dy = -dy_k if layer == "B.Cu" else dy_k
            pcb_items.append(
                _pcb_fp(0xC4000 + i * 0x20, ref, "USB_C", "Connector_USB:HRO-TYPE-C-31-M-12", x, y, rot=rot, layer=layer,
                        path=f"/{root_u}/{su}",
                        pads=[("1", dx_k - 0.5, pad_dy, n1), ("2", dx_k + 0.5, pad_dy, n2)], net_map=nm)
            )
        (proj / "p.kicad_pro").write_text(PRO_TEXT, encoding="utf-8")
        (proj / "p.kicad_sch").write_text(_sch_doc(root_u, sch_items), encoding="utf-8")
        (proj / "p.kicad_pcb").write_text(
            _pcb_doc(pcb_items, nets=nm, use_aux=True, aux_origin=(5.0, 10.0), width=100.0, height=70.0),
            encoding="utf-8",
        )

        run_dir = self.start_run(proj / "p.kicad_pro", "asym-usb")
        # Make run VERIFIED-eligible (real ERC + review evidence + bound PASS gate + real final PASS).
        self.assertEqual(kai("erc", run_dir, "--force")[0], 0)
        write_json(run_dir / "analysis" / "deep_review.json", {"findings": [], "quarantined": []})
        write_json(run_dir / "reports" / "deep-review-summary.json", {
            "source": "kai review-merge",
            "bound_inputs": exportmod.review_bound_inputs(Run(run_dir)),
            "verified": 0, "quarantined": [],
        })
        self.assertEqual(kai("gate", run_dir, "--status", "PASS", "--reason", "clean")[0], 0)
        self.assertEqual(kai("final", run_dir)[0], 0)

        # 1. Rotation-only rule (NO offset_x_mm / offset_y_mm): rotations verified, BUT asymmetric origin MUST be
        #    caught in unverified_positions, emit stderr warning, and force UNVERIFIED EXPERIMENT!
        rot_only = run_dir / "scratch" / "rot-only.json"
        write_json(rot_only, [{"pattern": r"^HRO-TYPE-C-31-M-12$", "offset_deg": 0.0, "bottom_offset_deg": 0.0}])
        rc, out1, err1 = kai("export", run_dir, "jlcpcb", "--label", "asym-no-xy", "--rotations", "scratch/rot-only.json")
        self.assertEqual(rc, 0, err1)
        man1 = read_json(run_dir / "exports" / "asym-no-xy" / "manifest.json")
        self.assertTrue(man1["ok"], man1["errors"])
        self.assertEqual(man1["jlcpcb"]["unverified_rotations"], [])
        self.assertEqual(len(man1["jlcpcb"]["unverified_positions"]), 8)
        self.assertEqual(out1["jlcpcb"]["unverified_position_count"], 8)
        self.assertEqual(man1["release_status"], "UNVERIFIED EXPERIMENT")
        self.assertIn("asymmetric footprint origin", err1)
        self.assertTrue(any("asymmetric footprint origin" in r for r in man1["release_reasons"]), man1["release_reasons"])
        expected_dist = round((dx_k ** 2 + dy_k ** 2) ** 0.5, 4)
        for item in man1["jlcpcb"]["unverified_positions"]:
            self.assertEqual(item["reason"], "asymmetric_origin_no_xy_rule")
            self.assertAlmostEqual(item["origin_offset_mm"], expected_dist, places=2)
            self.assertAlmostEqual(item["suggested_local_offset_mm"][0], dx_cpl, places=3)
            self.assertAlmostEqual(item["suggested_local_offset_mm"][1], dy_cpl, places=3)

        # 2. Explicit XY offset rule (offset_x_mm=1.5, offset_y_mm=-5.095): clears unverified_positions, shifts every
        #    Mid X / Mid Y onto the exact pad bounding-box center across all 8 (Top/Bottom x 0/90/180/270) placements,
        #    records manifest.jlcpcb.position_offsets_applied, and achieves VERIFIED!
        rot_xy = run_dir / "scratch" / "rot-xy.json"
        write_json(rot_xy, [{
            "pattern": r"^HRO-TYPE-C-31-M-12$",
            "offset_deg": 0.0,
            "bottom_offset_deg": 0.0,
            "offset_x_mm": dx_cpl,
            "offset_y_mm": dy_cpl,
        }])
        rc, out2, err2 = kai("export", run_dir, "jlcpcb", "--label", "asym-with-xy", "--rotations", "scratch/rot-xy.json")
        self.assertEqual(rc, 0, err2)
        man2 = read_json(run_dir / "exports" / "asym-with-xy" / "manifest.json")
        self.assertTrue(man2["ok"], man2["errors"])
        self.assertEqual(man2["jlcpcb"]["unverified_rotations"], [])
        self.assertEqual(man2["jlcpcb"]["unverified_positions"], [])
        self.assertEqual(len(man2["jlcpcb"]["position_offsets_applied"]), 8)
        self.assertEqual(out2["jlcpcb"]["position_offset_count"], 8)
        self.assertEqual(man2["release_status"], "VERIFIED", man2["release_reasons"])
        self.assertNotIn(BANNER, err2)

        # Compare every output CPL (Mid X, Mid Y) against the actual KiCad pad_bbox_center converted to aux-origin Y-up!
        unv_by_ref = {item["ref"]: item for item in man1["jlcpcb"]["unverified_positions"]}
        _, cpl2 = parse_cpl_csv(run_dir / "exports" / "asym-with-xy" / "p-jlcpcb-cpl.csv")
        aux_x, aux_y = 5.0, 10.0
        for ref, _layer, _rot, _x, _y in placements:
            with self.subTest(ref=ref):
                pc = unv_by_ref[ref]["pad_bbox_center_mm"]
                exp_mid_x = pc[0] - aux_x
                exp_mid_y = -(pc[1] - aux_y)
                got_mid_x = float(cpl2[ref]["Mid X"].removesuffix("mm"))
                got_mid_y = float(cpl2[ref]["Mid Y"].removesuffix("mm"))
                self.assertAlmostEqual(got_mid_x, exp_mid_x, places=3)
                self.assertAlmostEqual(got_mid_y, exp_mid_y, places=3)


class V201ProductionFixesTest(Phase3RunBase):
    """Regressions for v2.0.1 production fixes: custom-pad bbox, JLCPCB THT/SMD split & --smd-only-bom,
    LCSC/Manufacturer netlist diff (including variant isolation), and conservative vendor-prefix rotations."""

    def test_vendor_prefix_rotations_conservative_and_wson_supported(self):
        rules = exportmod._validate_rotation_rules(list(exportmod.DEFAULT_JLCPCB_ROTATIONS), "builtin")
        # Standard JEDEC WSON matches +270 deg.
        wson = exportmod._match_rotation("Package_SON:WSON-8-1EP_3x2mm_P0.5mm_EP1.75x1.63mm", "WSON-8-1EP", rules)
        self.assertIsNotNone(wson)
        self.assertEqual(wson["offset_deg"], 270.0)
        # Vendor-prefixed footprints MUST stay unverified (never blanket-matched to +270 deg).
        for fpid in (
            "Diode_SMD:ST_QFN-2L_1.6x1.0mm",
            "Package_DFN_QFN:Texas_VQFN-RHL-20",
            "Package_DFN_QFN:Texas_WQFN-MR-100_3x3-DapStencil",
            "Package_SON:Winbond_USON-8-1EP_3x2mm_P0.5mm_EP0.2x1.6mm",
        ):
            with self.subTest(fpid=fpid):
                short = fpid.split(":", 1)[1]
                self.assertIsNone(exportmod._match_rotation(fpid, short, rules))

    def test_netlist_diff_tracks_lcsc_manufacturer_and_ignores_variant_fields(self):
        xml_old = self.root / "old.xml"
        xml_new = self.root / "new.xml"
        xml_old.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<export version="E"><components>\n'
            '  <comp ref="R1"><value>10k</value><footprint>Resistor_SMD:R_0402_1005Metric</footprint>\n'
            '    <fields><field name="MPN">RC0402</field><field name="LCSC">C25905</field>'
            '<field name="Manufacturer">Yageo</field></fields>\n'
            '    <variants><variant name="alt"><field name="LCSC">C999999</field></variant></variants>\n'
            '  </comp>\n'
            '</components><nets/></export>\n',
            encoding="utf-8",
        )
        xml_new.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<export version="E"><components>\n'
            '  <comp ref="R1"><value>10k</value><footprint>Resistor_SMD:R_0402_1005Metric</footprint>\n'
            '    <fields><field name="MPN">RC0402</field><field name="LCSC Part #">C144745</field>'
            '<field name="Manufacturer">Murata</field></fields>\n'
            '    <variants><variant name="alt"><field name="LCSC">C888888</field></variant></variants>\n'
            '  </comp>\n'
            '</components><nets/></export>\n',
            encoding="utf-8",
        )
        # Standalone kai.kicad_scripts.netlist_diff
        from kai.kicad_scripts import netlist_diff
        out_json = self.root / "nd.json"
        self.assertEqual(netlist_diff.main([str(xml_old), str(xml_new), "--json", str(out_json)]), 0)
        nd = read_json(out_json)
        self.assertIn("R1", nd["components_changed"])
        self.assertEqual(nd["components_changed"]["R1"][0]["lcsc"], "C25905")
        self.assertEqual(nd["components_changed"]["R1"][1]["lcsc"], "C144745")
        self.assertEqual(nd["components_changed"]["R1"][0]["manufacturer"], "Yageo")
        self.assertEqual(nd["components_changed"]["R1"][1]["manufacturer"], "Murata")

        # Shared schematic.diff_netlists(parse_netlist(...)) used by kai diff and edit --check agrees identically
        from kai import schematic
        ed = schematic.diff_netlists(schematic.parse_netlist(xml_old), schematic.parse_netlist(xml_new))
        self.assertEqual(ed["components_changed"]["R1"], nd["components_changed"]["R1"])

    @unittest.skipUnless(KICAD, "KiCad 10 required")
    def test_custom_pad_bbox_rotation_invariance_and_stock_qfn_diode(self):
        """P0 #1: _footprint_pad_bbox_center uses real copper polygons (custom pads, anchor-only, offset,
        multi-layer; excludes NPTH & paste-only) and stays invariant across F.Cu/B.Cu and 37 deg rotations."""
        script = r"""
import json, math, pathlib, tempfile, pcbnew
import sys
sys.path.insert(0, sys.argv[1])
from kai.kicad_scripts import kicad_ops
from kai.export import _suggest_jlcpcb_local_offset

out = {}
# 1. Stock KiCad 10 custom-pad diode Diode_SMD:D_QFN_3.3x3.3mm_P0.65mm -> 0.000 mm offset (not 0.563 mm!).
lib = pathlib.Path(r"C:\Program Files\KiCad\10.0\share\kicad\footprints\Diode_SMD.pretty")
if (lib / "D_QFN_3.3x3.3mm_P0.65mm.kicad_mod").is_file():
    b_stock = pcbnew.BOARD()
    fp_s = pcbnew.FootprintLoad(str(lib), "D_QFN_3.3x3.3mm_P0.65mm", False)
    fp_s.SetPosition(pcbnew.VECTOR2I_MM(50.0, 50.0))
    b_stock.Add(fp_s)
    fp_s.SetOrientationDegrees(37.0)
    ctr, dist = kicad_ops._footprint_pad_bbox_center(fp_s, set(b_stock.GetEnabledLayers().CuStack()))
    out["stock_qfn_diode_offset"] = dist

# 2. Synthetic custom pad (anchor 0.5x0.5, polygon [-0.45..1.65, -1.25..1.25] at pad pos (2.0, 1.0) -> true
#    local center (2.6, 1.0) in KiCad Y-down = (2.6, -1.0) in CPL Y-up), PLUS NPTH hole at (15, 15) and
#    paste-only pad at (-15, -15) that MUST be ignored!
sexpr = '''(kicad_pcb (version 20240108) (generator "test") (generator_version "10.0")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (34 "B.Paste" user) (35 "F.Paste" user) (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user))
  (net 0 "")
  (footprint "Test:CustomSW" (layer "F.Cu") (at 50 50 0)
    (property "Reference" "SW2" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "SW" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd custom (at 2.0 1.0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask")
      (options (clearance outline) (anchor circle))
      (primitives (gr_poly (pts (xy -0.45 -1.25) (xy 1.65 -1.25) (xy 1.65 1.25) (xy -0.45 1.25)) (width 0) (fill yes))))
    (pad "" np_thru_hole circle (at 15.0 15.0) (size 3.0 3.0) (drill 3.0) (layers "*.Cu" "*.Mask"))
    (pad "" smd rect (at -15.0 -15.0) (size 2.0 2.0) (layers "F.Paste"))
  )
  (footprint "Test:AnchorOnly" (layer "F.Cu") (at 80 50 0)
    (property "Reference" "A1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "A" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd custom (at 1.5 0.0) (size 0.8 0.8) (layers "F.Cu" "F.Paste" "F.Mask")
      (options (clearance outline) (anchor circle)) (primitives))
  )
  (footprint "Test:EmptyCopper" (layer "F.Cu") (at 90 50 0) (attr smd)
    (property "Reference" "E1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "E" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Paste"))
  )
)'''
cases = []
with tempfile.TemporaryDirectory() as td:
    pb = pathlib.Path(td) / "custom.kicad_pcb"
    pb.write_text(sexpr, encoding="utf-8")
    for flip in (False, True):
        for deg in (0.0, 37.0, 90.0, 180.0, 270.0):
            b = pcbnew.LoadBoard(str(pb))
            fps = {fp.GetReference(): fp for fp in b.GetFootprints()}
            fp = fps["SW2"]
            if flip:
                fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
            fp.SetOrientationDegrees(deg)
            meta = {f["ref"]: f for f in kicad_ops.collect_sync_meta(b)["footprints"]}
            m = meta["SW2"]
            side = "Bottom" if m["layer"] == "B.Cu" else "Top"
            sug = _suggest_jlcpcb_local_offset(m["pos"], m["pad_bbox_center"], m["rotation"], side)
            cases.append({"flip": flip, "deg": deg, "dist": m["origin_offset_mm"], "sug": sug})
            if not flip and deg == 0.0:
                out["anchor_only_offset"] = meta["A1"]["origin_offset_mm"]
                out["empty_copper_center"] = meta["E1"]["pad_bbox_center"]
out["cases"] = cases
print(json.dumps(out))
"""
        rc, so, err, _ = core.run_cmd([core.KICAD_PY, "-c", script, str(REPO / "src")], timeout=120)
        self.assertEqual(rc, 0, err)
        data = json.loads(so.strip().splitlines()[-1])
        if "stock_qfn_diode_offset" in data:
            self.assertLessEqual(data["stock_qfn_diode_offset"], 0.005)
        self.assertAlmostEqual(data["anchor_only_offset"], 1.5, places=3)
        self.assertIsNone(data["empty_copper_center"])
        expected_dist = round((2.6 ** 2 + 1.0 ** 2) ** 0.5, 4)
        for c in data["cases"]:
            with self.subTest(flip=c["flip"], deg=c["deg"]):
                self.assertAlmostEqual(c["dist"], expected_dist, places=3)
                self.assertAlmostEqual(c["sug"][0], 2.6, places=3)
                self.assertAlmostEqual(c["sug"][1], -1.0, places=3)

    @unittest.skipUnless(KICAD, "KiCad 10 required")
    def test_jlcpcb_tht_smd_lcsc_split_smd_only_bom_and_final_procurement_diff(self):
        """P1 #3 & P1 #5 live KiCad 10 test: mixed SMD/THT BOM/CPL split, --smd-only-bom, and final
        procurement_changed tracking LCSC + Manufacturer edits while preserving 4-tuple components_changed."""
        proj = self.root / "src-mixed" / "proj"
        proj.mkdir(parents=True, exist_ok=True)
        root_u = uid(0xD1000)
        s_r1, s_r2, s_sw1, s_nb = uid(0xD1011), uid(0xD1012), uid(0xD1013), uid(0xD1014)
        sch_items = [
            _sch_sym("R1", "10k", "Resistor_SMD:R_0603_1608Metric", s_r1, root_u, 40, 40,
                     pin_seed=0xD1100, extra_fields={"LCSC": "C25905", "Manufacturer": "Yageo"}),
            _sch_nc(40, 37.46, 0xD1200), _sch_nc(40, 42.54, 0xD1201),
            _sch_sym("R2", "4.7k", "Resistor_SMD:R_0603_1608Metric", s_r2, root_u, 60, 40,
                     pin_seed=0xD1110),
            _sch_nc(60, 37.46, 0xD1202), _sch_nc(60, 42.54, 0xD1203),
            _sch_sym("SW1", "MX_Switch", "Button_Switch_Keyboard:SW_Cherry_MX_1.00u_PCB", s_sw1, root_u, 80, 40,
                     pin_seed=0xD1120),
            _sch_nc(80, 37.46, 0xD1204), _sch_nc(80, 42.54, 0xD1205),
            _sch_sym("R_NOBOM", "0R", "Resistor_SMD:R_0603_1608Metric", s_nb, root_u, 100, 40,
                     pin_seed=0xD1130, in_bom=False),
            _sch_nc(100, 37.46, 0xD1206), _sch_nc(100, 42.54, 0xD1207),
        ]
        nm = {"": 0}
        for ref in ("R1", "R2", "SW1", "R_NOBOM"):
            nm[f"unconnected-({ref}-Pad1)"] = len(nm)
            nm[f"unconnected-({ref}-Pad2)"] = len(nm)
        tht_sw = (
            f'(footprint "Button_Switch_Keyboard:SW_Cherry_MX_1.00u_PCB" (layer "F.Cu") (uuid "{uid(0xD2300)}") '
            f'(at 28 15 0) (path "/{root_u}/{s_sw1}") (attr through_hole) '
            f'(property "Reference" "SW1" (at 0 -2 0) (layer "F.SilkS") (uuid "{uid(0xD2301)}") {FONT})'
            f'(property "Value" "MX_Switch" (at 0 2 0) (layer "F.Fab") (uuid "{uid(0xD2302)}") {FONT})'
            f'(pad "1" thru_hole circle (at -1.5 0) (size 1.6 1.6) (drill 1.0) (layers "*.Cu" "*.Mask") '
            f'(net {nm["unconnected-(SW1-Pad1)"]} "unconnected-(SW1-Pad1)") (uuid "{uid(0xD2308)}"))'
            f'(pad "2" thru_hole circle (at 1.5 0) (size 1.6 1.6) (drill 1.0) (layers "*.Cu" "*.Mask") '
            f'(net {nm["unconnected-(SW1-Pad2)"]} "unconnected-(SW1-Pad2)") (uuid "{uid(0xD2309)}"))'
            ')'
        )
        pcb_items = [
            _pcb_fp(0xD2100, "R1", "10k", "Resistor_SMD:R_0603_1608Metric", 10, 10, path=f"/{root_u}/{s_r1}",
                    pads=[("1", -0.5, 0.0, "unconnected-(R1-Pad1)"), ("2", 0.5, 0.0, "unconnected-(R1-Pad2)")], net_map=nm),
            _pcb_fp(0xD2200, "R2", "4.7k", "Resistor_SMD:R_0603_1608Metric", 18, 10, path=f"/{root_u}/{s_r2}",
                    pads=[("1", -0.5, 0.0, "unconnected-(R2-Pad1)"), ("2", 0.5, 0.0, "unconnected-(R2-Pad2)")], net_map=nm),
            tht_sw,
            _pcb_fp(0xD2400, "R_NOBOM", "0R", "Resistor_SMD:R_0603_1608Metric", 10, 20, path=f"/{root_u}/{s_nb}",
                    attrs="smd exclude_from_bom",
                    pads=[("1", -0.5, 0.0, "unconnected-(R_NOBOM-Pad1)"), ("2", 0.5, 0.0, "unconnected-(R_NOBOM-Pad2)")], net_map=nm),
        ]
        (proj / "p.kicad_pro").write_text(PRO_TEXT, encoding="utf-8")
        (proj / "p.kicad_sch").write_text(_sch_doc(root_u, sch_items), encoding="utf-8")
        (proj / "p.kicad_pcb").write_text(_pcb_doc(pcb_items, nets=nm, use_aux=False), encoding="utf-8")

        run_dir = self.start_run(proj / "p.kicad_pro", "mixed-tht")

        # 1. Default jlcpcb export keeps all BOM parts and splits missing_lcsc into SMD vs THT by actual CPL membership.
        rc1, out1, err1 = kai("export", run_dir, "jlcpcb", "--label", "mix-all")
        self.assertEqual(rc1, 0, err1)
        m1 = read_json(run_dir / "exports" / "mix-all" / "manifest.json")["jlcpcb"]
        self.assertEqual(m1["bom_mode"], "all")
        self.assertEqual(m1["bom_parts"], 3)
        self.assertEqual(m1["cpl_parts"], 3)
        self.assertEqual(m1["missing_lcsc_refs"], ["R2", "SW1"])
        self.assertEqual(m1["missing_lcsc_smd_refs"], ["R2"])
        self.assertEqual(m1["missing_lcsc_tht_refs"], ["SW1"])
        self.assertEqual(m1["bom_only_refs"], ["SW1"])
        self.assertEqual(m1["cpl_only_refs"], ["R_NOBOM"])
        self.assertEqual((out1["jlcpcb"]["missing_lcsc_smd_count"], out1["jlcpcb"]["missing_lcsc_tht_count"]), (1, 1))

        # 2. --smd-only-bom emits only CPL-present SMT parts in BOM CSV and clears THT noise.
        rc2, out2, err2 = kai("export", run_dir, "jlcpcb", "--label", "mix-smd", "--smd-only-bom")
        self.assertEqual(rc2, 0, err2)
        m2 = read_json(run_dir / "exports" / "mix-smd" / "manifest.json")["jlcpcb"]
        self.assertEqual(m2["bom_mode"], "smd_only")
        self.assertEqual(m2["bom_parts"], 2)
        self.assertEqual(m2["excluded_non_smd_bom"], ["SW1"])
        self.assertEqual(m2["missing_lcsc_refs"], ["R2"])
        self.assertEqual(m2["missing_lcsc_smd_refs"], ["R2"])
        self.assertEqual(m2["missing_lcsc_tht_refs"], [])
        self.assertEqual(m2["bom_only_refs"], [])
        self.assertEqual(m2["cpl_only_refs"], ["R_NOBOM"])
        self.assertEqual(out2["jlcpcb"]["bom_mode"], "smd_only")
        _, bom_rows = parse_bom_csv(run_dir / "exports" / "mix-smd" / "p-jlcpcb-bom.csv")
        bom_des = {r["Designator"] for r in bom_rows}
        self.assertEqual(bom_des, {"R1", "R2"})

        # 3. --smd-only-bom refused on non-jlcpcb export kinds.
        rc_ref, _o_ref, err_ref = kai("export", run_dir, "bom", "--label", "bad-flag", "--smd-only-bom")
        self.assertNotEqual(rc_ref, 0)
        self.assertIn("--smd-only-bom", err_ref)

        # 4. Edit ONLY R1's LCSC and Manufacturer in work/p.kicad_sch -> kai final reports procurement_changed
        #    while preserving legacy 4-tuple components_changed compatibility, and kai report surfaces it.
        wsch = run_dir / "work" / "proj" / "p.kicad_sch"
        wsch.write_text(
            wsch.read_text(encoding="utf-8").replace("C25905", "C144745").replace("Yageo", "Murata"),
            encoding="utf-8",
        )
        rc_f, out_f, err_f = kai("final", run_dir)
        self.assertIn(rc_f, (0, 1), err_f)
        final_disk = read_json(run_dir / "reports" / "final.json")
        sc = final_disk["schematic_changes"]
        self.assertEqual(sc["components_changed"], {})
        self.assertIn("R1", sc["procurement_changed"])
        self.assertEqual(sc["procurement_changed"]["R1"][0]["lcsc"], "C25905")
        self.assertEqual(sc["procurement_changed"]["R1"][1]["lcsc"], "C144745")
        self.assertEqual(sc["procurement_changed"]["R1"][0]["manufacturer"], "Yageo")
        self.assertEqual(sc["procurement_changed"]["R1"][1]["manufacturer"], "Murata")
        self.assertEqual(out_f["schematic_changes"]["procurement_changed"], 1)
        rc_rep, _o_rep, err_rep = kai("report", run_dir)
        self.assertEqual(rc_rep, 0, err_rep)
        rep_text = (run_dir / "reports" / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("Procurement changes (MPN/LCSC/Manufacturer): 1", rep_text)
        self.assertIn("C144745", rep_text)
        self.assertEqual(exportmod._pos_warn_label({"ref": "E1", "origin_offset_mm": None}), "E1 (empty copper envelope)")


if __name__ == "__main__":
    unittest.main()
