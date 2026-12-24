"""Regression tests for Phase 2: schematic-to-PCB sync (`kai pcb sync`) and intent-based local routing (`--connect` / `--intent`)."""
from __future__ import annotations

import argparse
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kai import (  # noqa: E402
    board as board_lib,
    cli,
    core,
    dispatch,
    edit,
    job_schema,
    library,
    pcb,
    pcb_build,
    pcb_connectivity,
    pcb_contract,
    pcb_io,
    pcb_route_intent,
    pcb_route_spec,
    pcb_sync,
    routing,
    schematic,
)
from kai import run as runmod  # noqa: E402
from kai.kicad_backend import get_backend  # noqa: E402
from kai.pcb_contract import ContractError  # noqa: E402
from kai.run import Run  # noqa: E402
from test_acceptance import FONT, kboard, kfp, kicad_run, kseg, uid  # noqa: E402
from test_pcb_build import changed, tree  # noqa: E402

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

FP_LIB_TABLE = (
    '(fp_lib_table\n'
    '  (version 7)\n'
    '  (lib (name "TestLib") (type "KiCad") (uri "${KIPRJMOD}/TestLib.pretty") (options "") (descr ""))\n'
    ')\n'
)


class Captured(io.TextIOWrapper):
    """Stdout/stderr stand-in supporting reconfigure() (used by core.print_json)."""

    def __init__(self):
        super().__init__(io.BytesIO(), encoding="utf-8")

    def getvalue(self) -> str:
        self.flush()
        return self.buffer.getvalue().decode("utf-8")


# --------------------------------------------------------------------------
# KiCad 10 fixture builders (.kicad_mod, .kicad_sch, .kicad_pcb, runs)
# --------------------------------------------------------------------------

def mod_r0402() -> str:
    return (
        '(footprint "R_0402"\n'
        '  (version 20240108)\n'
        '  (generator "kai_test")\n'
        '  (layer "F.Cu")\n'
        '  (attr smd)\n'
        '  (fp_text reference "REF**" (at 0 -1.2) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (fp_text value "R_0402" (at 0 1.2) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (pad "1" smd roundrect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        '  (pad "2" smd roundrect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        ')\n'
    )


def mod_quad4() -> str:
    return (
        '(footprint "Quad4"\n'
        '  (version 20240108)\n'
        '  (generator "kai_test")\n'
        '  (layer "F.Cu")\n'
        '  (attr smd)\n'
        '  (fp_text reference "REF**" (at 0 -2.0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (fp_text value "Quad4" (at 0 2.0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (pad "1" smd roundrect (at -1.0 -0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        '  (pad "2" smd roundrect (at -1.0 0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        '  (pad "3" smd roundrect (at 1.0 -0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        '  (pad "4" smd roundrect (at 1.0 0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        ')\n'
    )


def mod_duppad() -> str:
    return (
        '(footprint "DupPad"\n'
        '  (version 20240108)\n'
        '  (generator "kai_test")\n'
        '  (layer "F.Cu")\n'
        '  (attr smd)\n'
        '  (fp_text reference "REF**" (at 0 -2.0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (fp_text value "DupPad" (at 0 2.0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (pad "1" smd roundrect (at -1.0 -0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        '  (pad "1" smd roundrect (at -1.0 0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        '  (pad "2" smd roundrect (at 1.0 0.0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
        ')\n'
    )


def mod_nettie2() -> str:
    return (
        '(footprint "NetTie2"\n'
        '  (version 20240108)\n'
        '  (generator "kai_test")\n'
        '  (layer "F.Cu")\n'
        '  (attr smd)\n'
        '  (net_tie_pad_groups "1,2")\n'
        '  (fp_text reference "REF**" (at 0 -1.5) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (fp_text value "NetTie2" (at 0 1.5) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
        '  (pad "1" smd rect (at -0.3 0) (size 0.8 0.6) (layers "F.Cu"))\n'
        '  (pad "2" smd rect (at 0.3 0) (size 0.8 0.6) (layers "F.Cu"))\n'
        ')\n'
    )


def lib_files() -> dict[str, str]:
    return {
        "fp-lib-table": FP_LIB_TABLE,
        "TestLib.pretty/R_0402.kicad_mod": mod_r0402(),
        "TestLib.pretty/Quad4.kicad_mod": mod_quad4(),
        "TestLib.pretty/DupPad.kicad_mod": mod_duppad(),
        "TestLib.pretty/NetTie2.kicad_mod": mod_nettie2(),
    }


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
        '  )\n'
        ')'
    )


def _lib_sym_dual() -> str:
    return (
        '(symbol "Local:Dual" (in_bom yes) (on_board yes)\n'
        '  (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        '  (property "Value" "Dual" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
        '  (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '  (property "Datasheet" "~" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '  (symbol "Dual_1_1"\n'
        '    (pin passive line (at 0 2.54 270) (length 1.27) '
        '(name "A1" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))\n'
        '    (pin passive line (at 0 -2.54 90) (length 1.27) '
        '(name "A2" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))\n'
        '  )\n'
        '  (symbol "Dual_2_1"\n'
        '    (pin passive line (at 0 2.54 270) (length 1.27) '
        '(name "B1" (effects (font (size 1.27 1.27)))) (number "3" (effects (font (size 1.27 1.27)))))\n'
        '    (pin passive line (at 0 -2.54 90) (length 1.27) '
        '(name "B2" (effects (font (size 1.27 1.27)))) (number "4" (effects (font (size 1.27 1.27)))))\n'
        '  )\n'
        ')'
    )


def _sch_prop(name: str, value: str, x: float, y: float, *, hide: bool = False) -> str:
    h = " (hide yes)" if hide else ""
    return f'(property "{name}" "{value}" (at {x} {y} 0) (effects (font (size 1.27 1.27)){h}))'


def _sch_symbol(
    lib_id: str,
    ref: str,
    value: str,
    fpid: str,
    sym_uuid: str,
    x: float,
    y: float,
    *,
    unit: int = 1,
    in_bom: bool = True,
    on_board: bool = True,
    dnp: bool = False,
    pins: tuple[str, ...] = ("1", "2"),
    pin_seed: int = 0x50000,
    extra_fields: dict[str, str] | None = None,
    instances: list[tuple[str, str, int]] | None = None,
    root_uuid: str | None = None,
) -> str:
    props = [
        _sch_prop("Reference", ref, x, y - 4),
        _sch_prop("Value", value, x, y + 4),
        _sch_prop("Footprint", fpid, x, y + 6, hide=True),
        _sch_prop("Datasheet", "~", x, y + 8, hide=True),
    ]
    for idx, (fk, fv) in enumerate((extra_fields or {}).items()):
        props.append(_sch_prop(fk, fv, x, y + 10 + idx * 2, hide=True))
    pin_forms = [f'(pin "{p}" (uuid "{uid(pin_seed + i)}"))' for i, p in enumerate(pins)]
    inst_rows = instances if instances is not None else [(f"/{root_uuid}", ref, unit)]
    inst_str = " ".join(f'(path "{pth}" (reference "{iref}") (unit {iunit}))' for pth, iref, iunit in inst_rows)
    return (
        f'(symbol (lib_id "{lib_id}") (at {x} {y} 0) (unit {unit}) '
        f'(in_bom {"yes" if in_bom else "no"}) (on_board {"yes" if on_board else "no"}) '
        f'(dnp {"yes" if dnp else "no"}) (uuid "{sym_uuid}")\n'
        f'  {" ".join(props)}\n'
        f'  {" ".join(pin_forms)}\n'
        f'  (instances (project "p" {inst_str}))\n'
        f')'
    )


def _sch_label(name: str, x: float, y: float, label_uuid: str, *, global_label: bool = True) -> str:
    if global_label:
        return (
            f'(global_label "{name}" (shape passive) (at {x} {y} 0) '
            f'(effects (font (size 1.27 1.27))) (uuid "{label_uuid}"))'
        )
    return f'(label "{name}" (at {x} {y} 0) (effects (font (size 1.27 1.27))) (uuid "{label_uuid}"))'


def _sch_doc(doc_uuid: str, lib_syms: list[str], body: list[str]) -> str:
    return (
        '(kicad_sch (version 20250114) (generator "kai_test") (generator_version "10.0")\n'
        f'  (uuid "{doc_uuid}")\n'
        '  (paper "A4")\n'
        f'  (lib_symbols {" ".join(lib_syms)})\n'
        f'  {" ".join(body)}\n'
        ')\n'
    )


def _board_fp(
    n: int,
    ref: str,
    value: str,
    fpid: str,
    x: float,
    y: float,
    *,
    path: str = "",
    pads_sexpr: str = "",
    extra_props: str = "",
    extra_body: str = "",
    attrs: str = "smd",
) -> str:
    base = 0x20000 + n * 32
    path_s = f'(path "{path}") ' if path else ""
    attr_s = f"(attr {attrs}) " if attrs else ""
    props = (
        f'(property "Reference" "{ref}" (at 0 -1.2 0) (layer "F.SilkS") (uuid "{uid(base + 1)}") {FONT})'
        f'(property "Value" "{value}" (at 0 1.2 0) (layer "F.Fab") (uuid "{uid(base + 2)}") {FONT})'
        f'(property "Datasheet" "" (at 0 0 0) (layer "F.Fab") (hide yes) (uuid "{uid(base + 3)}") {FONT})'
        f'(property "Description" "" (at 0 0 0) (layer "F.Fab") (hide yes) (uuid "{uid(base + 4)}") {FONT})'
        f"{extra_props}"
    )
    return (
        f'(footprint "{fpid}" (layer "F.Cu") (uuid "{uid(base)}") (at {x} {y} 0) '
        f'{path_s}{attr_s}{extra_body}{props}{pads_sexpr})'
    )


def make_project_run(
    case: unittest.TestCase,
    files: dict[str, str],
    *,
    name: str = "20260101-000000-phase2",
    critical_nets: dict[str, dict] | None = None,
) -> Run:
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    runs = Path(tmp.name) / "runs"
    runs.mkdir()
    patch = mock.patch.object(runmod, "RUNS", runs)
    patch.start()
    case.addCleanup(patch.stop)
    case.addCleanup(core.set_active_run, None)
    run_dir = runs / name
    for tree_name in ("work", "original"):
        for rel, text in files.items():
            target = run_dir / tree_name / "proj" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
    (run_dir / "run.json").write_text(
        json.dumps({"project_rel_dir": "proj", "project_name": "p", "copied_dirs": ["proj"], "accepted": []}),
        encoding="utf-8",
    )
    if critical_nets is not None:
        (run_dir / "critical-nets.json").write_text(json.dumps({"nets": critical_nets}), encoding="utf-8")
    return Run(run_dir)


def read_sync_meta(board_path: Path) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "sync-meta.json"
        res = get_backend().sync_meta(board_path, out, timeout=120.0)
        if res.returncode != 0:
            raise AssertionError(f"sync_meta failed (rc={res.returncode}): {res.stderr}")
        return core.read_json(out)


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = Captured(), Captured()
    with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
        try:
            rc = cli.main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, out.getvalue(), err.getvalue()


def leading_json(text: str) -> dict:
    """Parse the leading JSON object printed by CLI commands that append human hints afterwards."""
    obj, _end = json.JSONDecoder().raw_decode(text.lstrip())
    return obj


def non_side_changes(before: dict, after: dict) -> list[str]:
    """Files changed in a run tree excluding KiCad's .kicad_prl view state and kai's .kai-lock."""
    return [
        k for k in changed(before, after)
        if k != ".kai-lock" and not k.endswith(".kicad_prl")
    ]


# --------------------------------------------------------------------------
# Synthetic geometry / sync-meta helpers for fast preflight blocker tests
# --------------------------------------------------------------------------

def _rect(x0: float, y0: float, x1: float, y1: float) -> dict:
    return {"outer": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], "holes": []}


def _synth_pad(
    pid: str,
    fp_id: str,
    number: str,
    net: str,
    cx: float,
    cy: float,
    w: float = 0.6,
    h: float = 0.5,
    layer: str = "F.Cu",
) -> dict:
    return {
        "id": pid,
        "footprint": fp_id,
        "number": number,
        "net": net,
        "pos": [cx, cy],
        "rotation": 0.0,
        "kind": "smd",
        "plated": False,
        "layers": [layer],
        "copper": {layer: [_rect(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)]},
        "drill": None,
        "clearance": {"pad": None, "footprint": None},
        "locked": False,
        "group": None,
    }


def _synth_track(tid: str, net: str, x0: float, y0: float, x1: float, y1: float, layer: str = "F.Cu", w: float = 0.2) -> dict:
    import math
    return {
        "id": tid,
        "net": net,
        "layer": layer,
        "kind": "segment",
        "start": [x0, y0],
        "end": [x1, y1],
        "width": w,
        "length": math.hypot(x1 - x0, y1 - y0),
        "locked": False,
        "group": None,
    }


def _synth_geometry(footprints=(), pads=(), tracks=(), nets=("", "A", "B", "GND")) -> dict:
    return {
        "schema": "kai.pcb-geometry/1",
        "provenance": {
            "input_hashes": {"board": "a" * 64, "project": "b" * 64, "rules": None},
            "kicad_version": "10.0.0",
            "tolerance": 0.005,
            "fill_mode": "saved",
            "simulated_removals": [],
        },
        "units": "mm",
        "frame": {"origin": [0, 0], "x_axis": "right", "y_axis": "down"},
        "layers": ["F.Cu", "B.Cu"],
        "nets": list(nets),
        "outline": [_rect(0, 0, 40, 30)],
        "footprints": list(footprints),
        "pads": list(pads),
        "tracks": list(tracks),
        "vias": [],
        "zones": [],
        "unsupported": [],
    }


def _synth_fp_geom(fp_id: str, ref: str, x: float = 10.0, y: float = 10.0) -> dict:
    return {
        "id": fp_id,
        "ref": ref,
        "pos": [x, y],
        "rotation": 0.0,
        "side": "F",
        "courtyards": {},
        "reference_text": {"pos": [x, y - 1], "rotation": 0.0, "layer": "F.SilkS"},
        "locked": False,
        "group": None,
    }


def _synth_fp_meta(
    fp_id: str,
    ref: str,
    *,
    value: str = "10k",
    fpid: str = "TestLib:R_0402",
    path: str = "",
    pads: list[dict] | None = None,
    dnp: bool = False,
    exclude_from_bom: bool = False,
    exclude_from_pos_files: bool = False,
    board_only: bool = False,
    is_net_tie: bool = False,
    fields: dict | None = None,
) -> dict:
    return {
        "id": fp_id,
        "ref": ref,
        "value": value,
        "fpid": fpid,
        "path": path,
        "layer": "F.Cu",
        "pos": [10.0, 10.0],
        "rotation": 0.0,
        "locked": False,
        "dnp": dnp,
        "exclude_from_bom": exclude_from_bom,
        "exclude_from_pos_files": exclude_from_pos_files,
        "board_only": board_only,
        "is_net_tie": is_net_tie,
        "fields": fields if fields is not None else {"Datasheet": {"id": uid(0x9001), "text": "", "visible": False}},
        "pads": pads or [],
    }


def _synth_comp(
    ref: str,
    *,
    value: str = "10k",
    footprint: str = "TestLib:R_0402",
    kiid_paths: list[str] | None = None,
    dnp: bool = False,
    exclude_from_board: bool = False,
    exclude_from_bom: bool = False,
    exclude_from_pos_files: bool = False,
    fields: dict[str, str] | None = None,
) -> dict:
    paths = kiid_paths if kiid_paths is not None else [f"/{uid(0x3001)}"]
    return {
        "ref": ref,
        "value": value,
        "footprint": footprint,
        "datasheet": "~",
        "description": "",
        "dnp": dnp,
        "exclude_from_board": exclude_from_board,
        "exclude_from_bom": exclude_from_bom,
        "exclude_from_pos_files": exclude_from_pos_files,
        "kiid_path": paths[-1] if paths else "",
        "kiid_paths": paths,
        "fields": dict(fields or {}),
    }


# --------------------------------------------------------------------------
# Unit / Preflight tests (no KiCad needed): blockers, flags, Net-Tie, board_only
# --------------------------------------------------------------------------

class SyncPreflightAndRulesTest(unittest.TestCase):
    def _base_run(self, extra_files: dict[str, str] | None = None) -> Run:
        files = {
            "p.kicad_pcb": "(kicad_pcb)",
            "p.kicad_pro": PRO_TEXT,
            "p.kicad_sch": "(kicad_sch)",
            **lib_files(),
            **(extra_files or {}),
        }
        return make_project_run(self, files, name="20260101-000000-preflight")

    def _run_plan(
        self,
        run: Run,
        *,
        nl: dict,
        geometry: dict,
        sync_meta: dict,
        net_tie_groups: dict | None = None,
        routed_pads: dict | None = None,
        resolver: library.FootprintResolver | None = None,
    ) -> pcb_sync.SyncPlan:
        pf = run.project_files("work")
        rp = routed_pads if routed_pads is not None else pcb_sync._routed_pad_map(geometry)
        return pcb_sync._compute_plan(
            selector="work",
            proj_dir=pf["pcb"].parent,
            pro_path=pf["pro"],
            sch=pf["sch"],
            pcb=pf["pcb"],
            hashes=geometry["provenance"]["input_hashes"],
            nl=nl,
            geometry=geometry,
            sync_meta=sync_meta,
            net_tie_groups=net_tie_groups or {},
            routed_pads=rp,
            resolver=resolver,
        )

    def test_all_preflight_blockers_return_exit_2_and_leave_work_and_scratch_untouched(self):
        fp1, p1, p2 = uid(0x101), uid(0x102), uid(0x103)
        fp2, p3 = uid(0x104), uid(0x105)
        path1, path2 = f"/{uid(0xA01)}", f"/{uid(0xA02)}"

        def base_board(pad1_net="A", pad2_net="", tracks=(), extra_fps=(), extra_meta=()):
            geom = _synth_geometry(
                footprints=[_synth_fp_geom(fp1, "R1"), *extra_fps],
                pads=[_synth_pad(p1, fp1, "1", pad1_net, 9.5, 10.0), _synth_pad(p2, fp1, "2", pad2_net, 10.5, 10.0)],
                tracks=list(tracks),
            )
            meta = {
                "footprints": [
                    _synth_fp_meta(
                        fp1,
                        "R1",
                        path=path1,
                        pads=[
                            {"id": p1, "number": "1", "net": pad1_net, "geometry": "g1", "clearance": None},
                            {"id": p2, "number": "2", "net": pad2_net, "geometry": "g2", "clearance": None},
                        ],
                    ),
                    *extra_meta,
                ]
            }
            return geom, meta

        # Project table with an unchecked (non-KiCad Eagle) library for unchecked_library check.
        unchecked_table = (
            '(fp_lib_table\n  (version 7)\n'
            '  (lib (name "TestLib") (type "KiCad") (uri "${KIPRJMOD}/TestLib.pretty"))\n'
            '  (lib (name "LegacyLib") (type "Eagle") (uri "${KIPRJMOD}/legacy.lbr"))\n'
            ')\n'
        )
        run = self._base_run({"fp-lib-table": unchecked_table})
        proj_dir = run.project_files("work")["pcb"].parent
        resolver = library.FootprintResolver(proj_dir, run.project_files("work")["pro"], user_config=run.path / "no-cfg")

        geom_clean, meta_clean = base_board()
        # Same-net track connected to pad 1 (caught by pcb_connectivity).
        geom_conn, meta_conn = base_board(
            pad1_net="A",
            tracks=[_synth_track(uid(0x501), "A", 9.5, 10.0, 9.5, 5.0)],
        )
        # Cross-net track on net "B" touching pad 2 (currently on net "") — caught by direct proximity STRtree.
        geom_prox, meta_prox = base_board(
            pad2_net="",
            tracks=[_synth_track(uid(0x502), "B", 10.5, 10.0, 14.0, 10.0)],
        )
        # Ambiguous board KIID_PATH (two footprints sharing path1).
        geom_amb_brd, meta_amb_brd = base_board(
            extra_fps=[_synth_fp_geom(fp2, "R2", 20.0, 10.0)],
            extra_meta=[_synth_fp_meta(fp2, "R2", path=path1, pads=[{"id": p3, "number": "1", "net": "", "geometry": "g", "clearance": None}])],
        )
        # Multi-unit component matching two different board footprints via its two unit paths.
        geom_amb_match, meta_amb_match = base_board(
            extra_fps=[_synth_fp_geom(fp2, "R1_B", 20.0, 10.0)],
            extra_meta=[_synth_fp_meta(fp2, "R1_B", path=path2, pads=[])],
        )

        cases = [
            (
                "missing_library",
                {"components": [_synth_comp("R2", footprint="NoSuchLib:R_0402", kiid_paths=[path2])], "nets": []},
                geom_clean,
                meta_clean,
            ),
            (
                "unchecked_library",
                {"components": [_synth_comp("R2", footprint="LegacyLib:Part1", kiid_paths=[path2])], "nets": []},
                geom_clean,
                meta_clean,
            ),
            (
                "missing_kiid_path",
                {"components": [_synth_comp("R2", kiid_paths=[])], "nets": []},
                geom_clean,
                meta_clean,
            ),
            (
                "ambiguous_schematic_kiid_path",
                {
                    "components": [
                        _synth_comp("R2", kiid_paths=[path2]),
                        _synth_comp("R3", kiid_paths=[path2]),
                    ],
                    "nets": [],
                },
                geom_clean,
                meta_clean,
            ),
            (
                "ambiguous_board_kiid_path",
                {"components": [_synth_comp("R1", kiid_paths=[path1])], "nets": []},
                geom_amb_brd,
                meta_amb_brd,
            ),
            (
                "ambiguous_instance_match",
                {"components": [_synth_comp("R1", kiid_paths=[path1, path2])], "nets": []},
                geom_amb_match,
                meta_amb_match,
            ),
            (
                "duplicate_schematic_reference",
                {
                    "components": [
                        _synth_comp("R2", kiid_paths=[path2]),
                        _synth_comp("R2", kiid_paths=[f"/{uid(0xA03)}"]),
                    ],
                    "nets": [],
                },
                geom_clean,
                meta_clean,
            ),
            (
                "reference_collision",
                {"components": [_synth_comp("R1", kiid_paths=[path2])], "nets": []},
                geom_clean,
                meta_clean,
            ),
            (
                "footprint_replacement_deferred",
                {"components": [_synth_comp("R1", footprint="TestLib:Quad4", kiid_paths=[path1])], "nets": []},
                geom_clean,
                meta_clean,
            ),
            (
                "routed_pad_net_split",
                {
                    "components": [_synth_comp("R1", kiid_paths=[path1])],
                    "nets": [{"name": "B", "nodes": [{"ref": "R1", "pin": "1"}]}],
                },
                geom_conn,
                meta_conn,
            ),
            (
                "routed_pad_net_split",
                {
                    "components": [_synth_comp("R1", kiid_paths=[path1])],
                    "nets": [
                        {"name": "A", "nodes": [{"ref": "R1", "pin": "1"}, {"ref": "R1", "pin": "2"}]},
                    ],
                },
                geom_prox,
                meta_prox,
            ),
        ]

        before_tree = tree(run.path)
        for idx, (expected_kind, nl, geom, meta) in enumerate(cases):
            with self.subTest(case=idx, expected_kind=expected_kind):
                plan = self._run_plan(run, nl=nl, geometry=geom, sync_meta=meta, resolver=resolver)
                kinds = {b["kind"] for b in plan.blockers}
                self.assertIn(expected_kind, kinds, plan.blockers)
                with mock.patch.object(pcb_sync, "plan_sync", return_value=plan):
                    outcome = pcb_sync.sync(run, f"blk-{idx}")
                self.assertFalse(outcome.ok)
                self.assertEqual(outcome.exit_code, 2)
                self.assertFalse(outcome.changed)
                self.assertFalse((run.path / "scratch" / "edit" / f"blk-{idx}").exists())
        self.assertEqual(tree(run.path), before_tree)

    def test_nettie_valid_routed_and_non_nettie_touching_pads_in_plan(self):
        run = self._base_run()
        fp1, p1, p2 = uid(0x201), uid(0x202), uid(0x203)
        path1 = f"/{uid(0xB01)}"
        # Overlapping pads at x=9.7 and x=10.3 with width=0.8 (overlap [-0.1, +0.1] around x=10.0).
        touching_pads = [
            _synth_pad(p1, fp1, "1", "", 9.7, 10.0, w=0.8, h=0.6),
            _synth_pad(p2, fp1, "2", "", 10.3, 10.0, w=0.8, h=0.6),
        ]
        nl = {
            "components": [_synth_comp("NT1", footprint="TestLib:NetTie2", kiid_paths=[path1])],
            "nets": [
                {"name": "A", "nodes": [{"ref": "NT1", "pin": "1"}]},
                {"name": "B", "nodes": [{"ref": "NT1", "pin": "2"}]},
            ],
        }

        # 1. Valid unrouted Net-Tie: syncs cleanly without false blockers.
        geom_ok = _synth_geometry(footprints=[_synth_fp_geom(fp1, "NT1")], pads=touching_pads)
        meta_ok = {
            "footprints": [
                _synth_fp_meta(
                    fp1, "NT1", fpid="TestLib:NetTie2", path=path1, is_net_tie=True,
                    pads=[
                        {"id": p1, "number": "1", "net": "", "geometry": "g1", "clearance": None},
                        {"id": p2, "number": "2", "net": "", "geometry": "g2", "clearance": None},
                    ],
                )
            ]
        }
        plan_ok = self._run_plan(run, nl=nl, geometry=geom_ok, sync_meta=meta_ok, net_tie_groups={fp1.lower(): [{"1", "2"}]})
        self.assertEqual(plan_ok.blockers, [])
        pad_ops = [op for op in plan_ok.delta["operations"] if op["op"] == "pad_net"]
        self.assertEqual({(op["id"], op["net"]) for op in pad_ops}, {(p1, "A"), (p2, "B")})

        # 2. Routed Net-Tie (track touching tied pad 1 while pad 2 changes net): blocks with net_tie_conflict.
        pads_routed = [
            _synth_pad(p1, fp1, "1", "A", 9.7, 10.0, w=0.8, h=0.6),
            _synth_pad(p2, fp1, "2", "", 10.3, 10.0, w=0.8, h=0.6),
        ]
        geom_routed = _synth_geometry(
            footprints=[_synth_fp_geom(fp1, "NT1")],
            pads=pads_routed,
            tracks=[_synth_track(uid(0x601), "A", 9.7, 10.0, 6.0, 10.0)],
        )
        meta_routed = copy.deepcopy(meta_ok)
        meta_routed["footprints"][0]["pads"][0]["net"] = "A"
        plan_nt_routed = self._run_plan(
            run, nl=nl, geometry=geom_routed, sync_meta=meta_routed, net_tie_groups={fp1.lower(): [{"1", "2"}]}
        )
        self.assertEqual([b["kind"] for b in plan_nt_routed.blockers], ["net_tie_conflict"])

        # 3. Non-Net-Tie with physically touching pads assigned different nets: blocks with net_tie_conflict.
        meta_non_nt = copy.deepcopy(meta_ok)
        meta_non_nt["footprints"][0]["is_net_tie"] = False
        plan_short = self._run_plan(run, nl=nl, geometry=geom_ok, sync_meta=meta_non_nt)
        self.assertEqual([b["kind"] for b in plan_short.blockers], ["net_tie_conflict"])
        self.assertEqual([op for op in plan_short.delta["operations"] if op["op"] == "pad_net"], [])

    def test_dnp_exclude_from_board_bom_pos_and_board_only_flags_are_independent(self):
        run = self._base_run()
        proj_dir = run.project_files("work")["pcb"].parent
        resolver = library.FootprintResolver(proj_dir, run.project_files("work")["pro"], user_config=run.path / "no-cfg")
        fid_id = uid(0x301)
        geom = _synth_geometry(footprints=[_synth_fp_geom(fid_id, "FID1", 5.0, 5.0)])
        meta = {
            "footprints": [
                _synth_fp_meta(fid_id, "FID1", fpid="TestLib:Fid", path="", board_only=True, pads=[]),
            ]
        }
        nl = {
            "components": [
                _synth_comp("R_DNP", kiid_paths=[f"/{uid(0xC01)}"], dnp=True, exclude_from_board=False,
                            exclude_from_bom=False, exclude_from_pos_files=True),
                _synth_comp("R_BOM", kiid_paths=[f"/{uid(0xC02)}"], dnp=False, exclude_from_board=False,
                            exclude_from_bom=True, exclude_from_pos_files=False),
                _synth_comp("TP_EXCL", footprint="", kiid_paths=[f"/{uid(0xC03)}"], dnp=False,
                            exclude_from_board=True, exclude_from_bom=True, exclude_from_pos_files=True),
            ],
            "nets": [],
        }
        plan = self._run_plan(run, nl=nl, geometry=geom, sync_meta=meta, resolver=resolver)
        self.assertEqual(plan.blockers, [])
        self.assertEqual(plan.preserved_board_only, ["FID1"])
        self.assertEqual(plan.extra_board_footprints, [])
        self.assertEqual(plan.excluded_from_board, ["TP_EXCL"])
        inst = {op["item"]["ref"]: op["item"] for op in plan.delta["operations"] if op["op"] == "instantiate_footprint"}
        self.assertEqual(set(inst), {"R_DNP", "R_BOM"})
        self.assertEqual(
            inst["R_DNP"]["flags"],
            {"dnp": True, "exclude_from_bom": False, "exclude_from_pos_files": True, "board_only": False},
        )
        self.assertEqual(
            inst["R_BOM"]["flags"],
            {"dnp": False, "exclude_from_bom": True, "exclude_from_pos_files": False, "board_only": False},
        )


# --------------------------------------------------------------------------
# Live KiCad 10 end-to-end sync tests (#1 - #9)
# --------------------------------------------------------------------------

@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadSyncLiveTest(unittest.TestCase):
    def test_repeated_hierarchical_sheets_kiid_path_distinction_and_parity(self):
        root_u = uid(0x7001)
        sh_a, sh_b = uid(0x700A), uid(0x700B)
        sym_r = uid(0x7101)
        path_a, path_b = f"/{sh_a}/{sym_r}", f"/{sh_b}/{sym_r}"

        sub_sch = _sch_doc(
            uid(0x7002),
            [_lib_sym_r()],
            [
                _sch_symbol(
                    "Local:R", "R1", "10k", "TestLib:R_0402", sym_r, 50, 50,
                    pin_seed=0x7200,
                    instances=[(f"/{root_u}/{sh_a}", "R101", 1), (f"/{root_u}/{sh_b}", "R201", 1)],
                ),
                _sch_label("SIG", 50, 47.46, uid(0x7210), global_label=False),
                _sch_label("GND", 50, 52.54, uid(0x7211), global_label=True),
            ],
        )
        root_sch = _sch_doc(
            root_u,
            [],
            [
                (
                    f'(sheet (at 20 20) (size 20 15) (uuid "{sh_a}") '
                    '(property "Sheetname" "ChA" (at 20 19 0) (effects (font (size 1.27 1.27)))) '
                    '(property "Sheetfile" "ch.kicad_sch" (at 20 36 0) (effects (font (size 1.27 1.27)))))'
                ),
                (
                    f'(sheet (at 50 20) (size 20 15) (uuid "{sh_b}") '
                    '(property "Sheetname" "ChB" (at 50 19 0) (effects (font (size 1.27 1.27)))) '
                    '(property "Sheetfile" "ch.kicad_sch" (at 50 36 0) (effects (font (size 1.27 1.27)))))'
                ),
            ],
        )
        # Board already has R101 (stale value "1k", pad 1 unassigned); R201 must be instantiated independently.
        r101_pads = (
            f'(pad "1" smd roundrect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 0 "") (uuid "{uid(0x7301)}"))'
            f'(pad "2" smd roundrect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 3 "GND") (uuid "{uid(0x7302)}"))'
        )
        pcb_text = kboard(
            _board_fp(1, "R101", "1k", "TestLib:R_0402", 10, 10, path=path_a, pads_sexpr=r101_pads),
            cutout=False,
        )
        run = make_project_run(
            self,
            {
                "p.kicad_pcb": pcb_text,
                "p.kicad_pro": PRO_TEXT,
                "p.kicad_sch": root_sch,
                "ch.kicad_sch": sub_sch,
                **lib_files(),
            },
            name="20260101-000000-hier",
        )
        outcome = pcb_sync.sync(run, "hier")
        self.assertTrue(outcome.ok, outcome.plan.blockers)
        self.assertEqual(outcome.exit_code, 0)
        self.assertTrue(outcome.changed)
        self.assertEqual(outcome.parity["parity_count"], 0, outcome.parity)
        self.assertEqual([c["ref"] for c in outcome.plan.to_instantiate], ["R201"])
        self.assertEqual([c["ref"] for c in outcome.plan.to_update], ["R101"])

        edit_pcb = pcb_io.resolve_board(run, "edit:hier")
        meta = read_sync_meta(edit_pcb)
        by_ref = {fp["ref"]: fp for fp in meta["footprints"]}
        self.assertEqual(set(by_ref), {"R101", "R201"})
        self.assertEqual(by_ref["R101"]["path"].lower(), path_a.lower())
        self.assertEqual(by_ref["R201"]["path"].lower(), path_b.lower())
        self.assertEqual(by_ref["R101"]["value"], "10k")
        self.assertEqual(by_ref["R201"]["value"], "10k")
        self.assertEqual({p["number"]: p["net"] for p in by_ref["R101"]["pads"]}, {"1": "/ChA/SIG", "2": "GND"})
        self.assertEqual({p["number"]: p["net"] for p in by_ref["R201"]["pads"]}, {"1": "/ChB/SIG", "2": "GND"})

    def test_multi_unit_symbol_matching_and_parity(self):
        root_u = uid(0x7401)
        u1_a, u1_b = uid(0x7411), uid(0x7412)
        sch_v1 = _sch_doc(
            root_u,
            [_lib_sym_dual()],
            [
                _sch_symbol("Local:Dual", "U1", "DualV1", "TestLib:Quad4", u1_a, 60, 50,
                            unit=1, pins=("1", "2"), pin_seed=0x7420, root_uuid=root_u),
                _sch_label("A", 60, 47.46, uid(0x7430)),
                _sch_label("B", 60, 52.54, uid(0x7431)),
                _sch_symbol("Local:Dual", "U1", "DualV1", "TestLib:Quad4", u1_b, 90, 50,
                            unit=2, pins=("3", "4"), pin_seed=0x7440, root_uuid=root_u),
                _sch_label("GND", 90, 47.46, uid(0x7450)),
                _sch_label("SIG3", 90, 52.54, uid(0x7451)),
            ],
        )
        run = make_project_run(
            self,
            {
                "p.kicad_pcb": kboard(cutout=False),
                "p.kicad_pro": PRO_TEXT,
                "p.kicad_sch": sch_v1,
                **lib_files(),
            },
            name="20260101-000000-multiunit",
        )
        # Verify exported netlist has two tstamps and kiid_path picks the first (KiCad GetKIIDs().front()).
        with tempfile.TemporaryDirectory() as tmp:
            nl = pcb_sync._export_fresh_netlist(run.project_files("work")["sch"], Path(tmp), 120.0)
        u1_comp = next(c for c in nl["components"] if c["ref"] == "U1")
        self.assertEqual(len(u1_comp["kiid_paths"]), 2)
        self.assertEqual(u1_comp["kiid_path"], u1_comp["kiid_paths"][0])

        out1 = pcb_sync.sync(run, "mu")
        self.assertTrue(out1.ok, out1.plan.blockers)
        self.assertEqual(out1.parity["parity_count"], 0, out1.parity)
        edit_pcb = pcb_io.resolve_board(run, "edit:mu")
        meta1 = read_sync_meta(edit_pcb)
        self.assertEqual(len(meta1["footprints"]), 1)
        fp = meta1["footprints"][0]
        self.assertEqual(fp["ref"], "U1")
        self.assertEqual(fp["path"].lower(), u1_comp["kiid_path"].lower())
        self.assertEqual(
            {p["number"]: p["net"] for p in fp["pads"]},
            {"1": "A", "2": "B", "3": "GND", "4": "SIG3"},
        )
        # Update schematic value in the edit copy and continue sync to verify multi-unit matching on update.
        edit_sch = edit_pcb.with_suffix(".kicad_sch")
        edit_sch.write_text(sch_v1.replace("DualV1", "DualV2"), encoding="utf-8")
        out2 = pcb_sync.sync(run, "mu", continue_edit=True)
        self.assertTrue(out2.ok, out2.plan.blockers)
        self.assertTrue(out2.changed)
        self.assertEqual(out2.parity["parity_count"], 0, out2.parity)
        meta2 = read_sync_meta(edit_pcb)
        self.assertEqual(meta2["footprints"][0]["value"], "DualV2")

    def test_duplicate_pad_numbers_updated_atomically(self):
        root_u, sym_j1 = uid(0x7501), uid(0x7511)
        sch = _sch_doc(
            root_u,
            [_lib_sym_r()],
            [
                _sch_symbol("Local:R", "J1", "Conn", "TestLib:DupPad", sym_j1, 60, 50,
                            pin_seed=0x7520, root_uuid=root_u),
                _sch_label("A", 60, 47.46, uid(0x7530)),
                _sch_label("GND", 60, 52.54, uid(0x7531)),
            ],
        )
        p1a, p1b, p2 = uid(0x7541), uid(0x7542), uid(0x7543)
        dup_pads = (
            f'(pad "1" smd roundrect (at -1.0 -0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 0 "") (uuid "{p1a}"))'
            f'(pad "1" smd roundrect (at -1.0 0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 0 "") (uuid "{p1b}"))'
            f'(pad "2" smd roundrect (at 1.0 0.0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 3 "GND") (uuid "{p2}"))'
        )
        pcb_text = kboard(
            _board_fp(1, "J1", "Conn", "TestLib:DupPad", 15, 15, path=f"/{sym_j1}", pads_sexpr=dup_pads),
            cutout=False,
        )
        run = make_project_run(
            self,
            {"p.kicad_pcb": pcb_text, "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-duppad",
        )
        outcome = pcb_sync.sync(run, "dup")
        self.assertTrue(outcome.ok, outcome.plan.blockers)
        pad_ops = [op for op in outcome.plan.delta["operations"] if op["op"] == "pad_net"]
        self.assertEqual({(op["id"].lower(), op["net"]) for op in pad_ops}, {(p1a, "A"), (p1b, "A")})
        self.assertEqual(outcome.parity["parity_count"], 0, outcome.parity)

        meta = read_sync_meta(pcb_io.resolve_board(run, "edit:dup"))
        pad_map = {p["id"].lower(): p["net"] for p in meta["footprints"][0]["pads"]}
        self.assertEqual(pad_map[p1a], "A")
        self.assertEqual(pad_map[p1b], "A")
        self.assertEqual(pad_map[p2], "GND")

    def test_net_tie_valid_routed_and_non_net_tie_short_live(self):
        root_u, sym_nt = uid(0x7601), uid(0x7611)
        sch = _sch_doc(
            root_u,
            [_lib_sym_r()],
            [
                _sch_symbol("Local:R", "NT1", "NetTie2", "TestLib:NetTie2", sym_nt, 60, 50,
                            pin_seed=0x7620, root_uuid=root_u),
                _sch_label("A", 60, 47.46, uid(0x7630)),
                _sch_label("B", 60, 52.54, uid(0x7631)),
            ],
        )

        def make_nt_board(*, is_net_tie: bool, pad1_net: str = "", routed: bool = False) -> str:
            net_code = {"": 0, "A": 1, "B": 2}[pad1_net]
            pads = (
                f'(pad "1" smd rect (at -0.3 0) (size 0.8 0.6) (layers "F.Cu") '
                f'(net {net_code} "{pad1_net}") (uuid "{uid(0x7641)}"))'
                f'(pad "2" smd rect (at 0.3 0) (size 0.8 0.6) (layers "F.Cu") '
                f'(net 0 "") (uuid "{uid(0x7642)}"))'
            )
            extra = '(net_tie_pad_groups "1,2") ' if is_net_tie else ""
            fp = _board_fp(1, "NT1", "NetTie2", "TestLib:NetTie2", 15, 15,
                           path=f"/{sym_nt}", pads_sexpr=pads, extra_body=extra)
            items = [fp]
            if routed:
                items.append(kseg(0x7650, pad1_net or "A", 14.7, 15.0, 10.0, 15.0))
            return kboard(*items, cutout=False)

        # (a) Valid unrouted Net-Tie syncs cleanly and preserves is_net_tie.
        run_ok = make_project_run(
            self,
            {"p.kicad_pcb": make_nt_board(is_net_tie=True), "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-nt-ok",
        )
        out_ok = pcb_sync.sync(run_ok, "nt-ok")
        self.assertTrue(out_ok.ok, out_ok.plan.blockers)
        self.assertEqual(out_ok.exit_code, 0)
        self.assertEqual(out_ok.parity["parity_count"], 0, out_ok.parity)
        meta_ok = read_sync_meta(pcb_io.resolve_board(run_ok, "edit:nt-ok"))
        self.assertTrue(meta_ok["footprints"][0]["is_net_tie"])
        self.assertEqual({p["number"]: p["net"] for p in meta_ok["footprints"][0]["pads"]}, {"1": "A", "2": "B"})

        # (b) Routed Net-Tie refuses pad-net changes on tied peer pad with net_tie_conflict (exit 2, zero mutations).
        run_routed = make_project_run(
            self,
            {"p.kicad_pcb": make_nt_board(is_net_tie=True, pad1_net="A", routed=True),
             "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-nt-routed",
        )
        before_routed = tree(run_routed.path)
        out_routed = pcb_sync.sync(run_routed, "nt-routed")
        self.assertFalse(out_routed.ok)
        self.assertEqual(out_routed.exit_code, 2)
        self.assertIn("net_tie_conflict", {b["kind"] for b in out_routed.plan.blockers})
        self.assertEqual(non_side_changes(before_routed, tree(run_routed.path)), [])
        self.assertFalse((run_routed.path / "scratch" / "edit").exists())

        # (c) Routed Net-Tie where routed pad 1 itself changes net ("B" -> "A") refuses with routed_pad_net_split.
        run_routed_self = make_project_run(
            self,
            {"p.kicad_pcb": make_nt_board(is_net_tie=True, pad1_net="B", routed=True),
             "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-nt-routed-self",
        )
        before_self = tree(run_routed_self.path)
        out_self = pcb_sync.sync(run_routed_self, "nt-self")
        self.assertFalse(out_self.ok)
        self.assertEqual(out_self.exit_code, 2)
        self.assertIn("routed_pad_net_split", {b["kind"] for b in out_self.plan.blockers})
        self.assertEqual(non_side_changes(before_self, tree(run_routed_self.path)), [])
        self.assertFalse((run_routed_self.path / "scratch" / "edit").exists())

        # (d) Non-Net-Tie with physically touching pads assigned different nets blocks with net_tie_conflict.
        run_short = make_project_run(
            self,
            {"p.kicad_pcb": make_nt_board(is_net_tie=False), "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-nt-short",
        )
        before_short = tree(run_short.path)
        out_short = pcb_sync.sync(run_short, "nt-short")
        self.assertFalse(out_short.ok)
        self.assertEqual(out_short.exit_code, 2)
        self.assertIn("net_tie_conflict", {b["kind"] for b in out_short.plan.blockers})
        self.assertEqual(non_side_changes(before_short, tree(run_short.path)), [])
        self.assertFalse((run_short.path / "scratch" / "edit").exists())

    def test_custom_pad_clearance_and_existing_field_uuid_visibility_preserved(self):
        root_u, sym_r1 = uid(0x7701), uid(0x7711)
        mpn_uuid = uid(0x7720)
        p1_uuid, p2_uuid = uid(0x7731), uid(0x7732)
        custom_pads = (
            f'(pad "1" smd custom (at -0.8 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(net 1 "A") (clearance 0.35) '
            f'(options (clearance outline) (anchor rect)) '
            f'(primitives (gr_poly (pts (xy -0.3 -0.3) (xy 0.4 -0.3) (xy 0.4 0.1) (xy 0.1 0.4) (xy -0.3 0.4)) '
            f'(width 0) (fill yes))) (uuid "{p1_uuid}"))'
            f'(pad "2" smd roundrect (at 0.8 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 0 "") (clearance 0.25) (uuid "{p2_uuid}"))'
        )
        # Existing user field "MPN" is visible (no hide flag) with known UUID.
        existing_mpn = f'(property "MPN" "OLD-MPN" (at 0 2.5 0) (layer "F.Fab") (uuid "{mpn_uuid}") {FONT})'
        pcb_text = kboard(
            _board_fp(
                1, "R1", "10k", "TestLib:R_0402", 15, 15,
                path=f"/{sym_r1}", pads_sexpr=custom_pads, extra_props=existing_mpn,
            ),
            cutout=False,
        )
        sch = _sch_doc(
            root_u,
            [_lib_sym_r()],
            [
                _sch_symbol(
                    "Local:R", "R1", "22k", "TestLib:R_0402", sym_r1, 60, 50,
                    dnp=True, pin_seed=0x7740,
                    extra_fields={"MPN": "NEW-MPN", "LCSC": "C12345"},
                    root_uuid=root_u,
                ),
                _sch_label("A", 60, 47.46, uid(0x7750)),
                _sch_label("B", 60, 52.54, uid(0x7751)),
            ],
        )
        run = make_project_run(
            self,
            {"p.kicad_pcb": pcb_text, "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-preserve",
        )
        before_meta = read_sync_meta(run.project_files("work")["pcb"])
        bfp = before_meta["footprints"][0]
        bpads = {p["id"].lower(): p for p in bfp["pads"]}
        self.assertEqual(bfp["fields"]["MPN"], {"id": mpn_uuid, "text": "OLD-MPN", "visible": True})
        self.assertAlmostEqual(bpads[p1_uuid]["clearance"], 0.35)
        self.assertAlmostEqual(bpads[p2_uuid]["clearance"], 0.25)

        outcome = pcb_sync.sync(run, "preserve")
        self.assertTrue(outcome.ok, outcome.plan.blockers)
        self.assertEqual(outcome.parity["parity_count"], 0, outcome.parity)
        after_meta = read_sync_meta(pcb_io.resolve_board(run, "edit:preserve"))
        afp = after_meta["footprints"][0]
        apads = {p["id"].lower(): p for p in afp["pads"]}

        # Pad UUIDs, _pad_geometry hashes, and local clearances preserved verbatim.
        self.assertEqual(set(apads), {p1_uuid, p2_uuid})
        for pid in (p1_uuid, p2_uuid):
            self.assertEqual(apads[pid]["geometry"], bpads[pid]["geometry"])
            self.assertEqual(apads[pid]["clearance"], bpads[pid]["clearance"])
        self.assertEqual((apads[p1_uuid]["net"], apads[p2_uuid]["net"]), ("A", "B"))
        self.assertEqual((afp["value"], afp["dnp"]), ("22k", True))

        # Existing visible user field kept its exact UUID and visibility.
        self.assertEqual(afp["fields"]["MPN"], {"id": mpn_uuid, "text": "NEW-MPN", "visible": True})

        # Newly added user field is hidden with its generated UUID recorded in applied_entries.
        self.assertIn("LCSC", afp["fields"])
        self.assertEqual(afp["fields"]["LCSC"]["text"], "C12345")
        self.assertFalse(afp["fields"]["LCSC"]["visible"])
        recorded_lcsc = next(
            entry["field_ids"]["LCSC"]
            for entry in (outcome.build.applied_entries or [])
            if entry and "LCSC" in (entry.get("field_ids") or {})
        )
        self.assertEqual(afp["fields"]["LCSC"]["id"].lower(), recorded_lcsc.lower())

    def test_board_only_preservation_and_dnp_vs_exclude_from_board_live(self):
        root_u = uid(0x7801)
        sym_r1, sym_dnp, sym_nobom, sym_excl = uid(0x7811), uid(0x7812), uid(0x7813), uid(0x7814)
        fid_pad = f'(pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (net 0 "") (uuid "{uid(0x7821)}"))'
        fid_fp = _board_fp(
            1, "FID1", "Fiducial", "TestLib:Fid", 5, 5,
            path="", pads_sexpr=fid_pad, attrs="smd board_only exclude_from_pos_files exclude_from_bom",
        )
        sch = _sch_doc(
            root_u,
            [_lib_sym_r()],
            [
                _sch_symbol("Local:R", "R1", "10k", "TestLib:R_0402", sym_r1, 40, 50,
                            pin_seed=0x7830, root_uuid=root_u),
                _sch_label("A", 40, 47.46, uid(0x7838)),
                _sch_label("GND", 40, 52.54, uid(0x7839)),
                _sch_symbol("Local:R", "R_DNP", "0R", "TestLib:R_0402", sym_dnp, 70, 50,
                            dnp=True, on_board=True, in_bom=True, pin_seed=0x7840, root_uuid=root_u),
                _sch_label("A", 70, 47.46, uid(0x7848)),
                _sch_label("B", 70, 52.54, uid(0x7849)),
                _sch_symbol("Local:R", "R_NOBOM", "100R", "TestLib:R_0402", sym_nobom, 100, 50,
                            dnp=False, on_board=True, in_bom=False, pin_seed=0x7850, root_uuid=root_u),
                _sch_label("B", 100, 47.46, uid(0x7858)),
                _sch_label("GND", 100, 52.54, uid(0x7859)),
                _sch_symbol("Local:R", "TP_EXCL", "TP", "", sym_excl, 130, 50,
                            dnp=False, on_board=False, in_bom=False, pin_seed=0x7860, root_uuid=root_u),
                _sch_label("A", 130, 47.46, uid(0x7868)),
                _sch_label("GND", 130, 52.54, uid(0x7869)),
            ],
        )
        run = make_project_run(
            self,
            {"p.kicad_pcb": kboard(fid_fp, cutout=False), "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-flags",
        )
        before_meta = read_sync_meta(run.project_files("work")["pcb"])
        outcome = pcb_sync.sync(run, "flags")
        self.assertTrue(outcome.ok, outcome.plan.blockers)
        self.assertEqual(outcome.plan.preserved_board_only, ["FID1"])
        self.assertEqual(outcome.plan.excluded_from_board, ["TP_EXCL"])
        self.assertEqual(outcome.parity["parity_count"], 0, outcome.parity)

        after_meta = read_sync_meta(pcb_io.resolve_board(run, "edit:flags"))
        by_ref = {fp["ref"]: fp for fp in after_meta["footprints"]}
        self.assertEqual(set(by_ref), {"FID1", "R1", "R_DNP", "R_NOBOM"})
        self.assertNotIn("TP_EXCL", by_ref)
        self.assertEqual(by_ref["FID1"], before_meta["footprints"][0])
        self.assertTrue(by_ref["R_DNP"]["dnp"])
        self.assertFalse(by_ref["R_DNP"]["exclude_from_bom"])
        self.assertFalse(by_ref["R_NOBOM"]["dnp"])
        self.assertTrue(by_ref["R_NOBOM"]["exclude_from_bom"])

    def test_second_consecutive_sync_is_zero_change_idempotent_via_cli(self):
        root_u, sym_r1, sym_r2 = uid(0x7901), uid(0x7911), uid(0x7912)
        sch = _sch_doc(
            root_u,
            [_lib_sym_r()],
            [
                _sch_symbol("Local:R", "R1", "10k", "TestLib:R_0402", sym_r1, 50, 50,
                            pin_seed=0x7920, root_uuid=root_u),
                _sch_label("A", 50, 47.46, uid(0x7928)),
                _sch_label("GND", 50, 52.54, uid(0x7929)),
                _sch_symbol("Local:R", "R2", "4k7", "TestLib:R_0402", sym_r2, 80, 50,
                            pin_seed=0x7930, root_uuid=root_u),
                _sch_label("A", 80, 47.46, uid(0x7938)),
                _sch_label("B", 80, 52.54, uid(0x7939)),
            ],
        )
        r1_pads = (
            f'(pad "1" smd roundrect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 1 "A") (uuid "{uid(0x7941)}"))'
            f'(pad "2" smd roundrect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 3 "GND") (uuid "{uid(0x7942)}"))'
        )
        pcb_text = kboard(
            _board_fp(1, "R1", "1k", "TestLib:R_0402", 10, 10, path=f"/{sym_r1}", pads_sexpr=r1_pads),
            cutout=False,
        )
        run = make_project_run(
            self,
            {"p.kicad_pcb": pcb_text, "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-idem",
        )
        work_sha_before = core.sha256_file(run.project_files("work")["pcb"])

        rc1, out1, err1 = run_cli(["pcb", "sync", str(run.path), "idem"])
        self.assertEqual(rc1, 0, err1)
        payload1 = leading_json(out1)
        self.assertTrue(payload1["ok"])
        self.assertTrue(payload1["changed"])
        self.assertFalse(payload1["idempotent"])
        self.assertGreater(payload1["operations"], 0)
        self.assertEqual(payload1["parity"]["parity_count"], 0)

        edit_pcb = pcb_io.resolve_board(run, "edit:idem")
        edit_sha_after_1 = core.sha256_file(edit_pcb)
        self.assertEqual(core.sha256_file(run.project_files("work")["pcb"]), work_sha_before)

        rc2, out2, err2 = run_cli(["pcb", "sync", str(run.path), "idem", "--continue"])
        self.assertEqual(rc2, 0, err2)
        payload2 = leading_json(out2)
        self.assertTrue(payload2["ok"])
        self.assertEqual(payload2["operations"], 0)
        self.assertFalse(payload2["changed"])
        self.assertTrue(payload2["idempotent"])
        self.assertEqual(payload2["parity"]["parity_count"], 0)
        self.assertEqual(core.sha256_file(edit_pcb), edit_sha_after_1)
        self.assertEqual(core.sha256_file(run.project_files("work")["pcb"]), work_sha_before)

    def test_live_cross_net_proximity_and_deferred_replacement_block_without_mutation(self):
        root_u, sym_r1 = uid(0x7A01), uid(0x7A11)
        sch = _sch_doc(
            root_u,
            [_lib_sym_r()],
            [
                _sch_symbol("Local:R", "R1", "10k", "TestLib:R_0402", sym_r1, 50, 50,
                            pin_seed=0x7A20, root_uuid=root_u),
                _sch_label("A", 50, 47.46, uid(0x7A28)),
                _sch_label("B", 50, 52.54, uid(0x7A29)),
            ],
        )
        # Pad 2 sits at (10.5, 10.0) on net ""; track on net "GND" touches (10.5, 10.0) directly.
        r1_pads = (
            f'(pad "1" smd roundrect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 1 "A") (uuid "{uid(0x7A31)}"))'
            f'(pad "2" smd roundrect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 0 "") (uuid "{uid(0x7A32)}"))'
        )
        pcb_prox = kboard(
            _board_fp(1, "R1", "10k", "TestLib:R_0402", 10, 10, path=f"/{sym_r1}", pads_sexpr=r1_pads),
            kseg(0x7A40, "GND", 10.5, 10.0, 15.0, 10.0),
            cutout=False,
        )
        run_prox = make_project_run(
            self,
            {"p.kicad_pcb": pcb_prox, "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch, **lib_files()},
            name="20260101-000000-live-prox",
        )
        before_prox = tree(run_prox.path)
        rc, out, _err = run_cli(["pcb", "sync", str(run_prox.path), "prox"])
        self.assertEqual(rc, 2)
        self.assertIn("routed_pad_net_split", {b["kind"] for b in leading_json(out)["blockers"]})
        self.assertEqual(non_side_changes(before_prox, tree(run_prox.path)), [])
        self.assertFalse((run_prox.path / "scratch" / "edit").exists())

        # Deferred footprint replacement: schematic asks for TestLib:Quad4 while board has TestLib:R_0402.
        sch_replace = sch.replace("TestLib:R_0402", "TestLib:Quad4")
        pcb_unrouted = kboard(
            _board_fp(1, "R1", "10k", "TestLib:R_0402", 10, 10, path=f"/{sym_r1}", pads_sexpr=r1_pads),
            cutout=False,
        )
        run_repl = make_project_run(
            self,
            {"p.kicad_pcb": pcb_unrouted, "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch_replace, **lib_files()},
            name="20260101-000000-live-repl",
        )
        before_repl = tree(run_repl.path)
        rc2, out2, _err2 = run_cli(["pcb", "sync", str(run_repl.path), "repl"])
        self.assertEqual(rc2, 2)
        self.assertIn("footprint_replacement_deferred", {b["kind"] for b in leading_json(out2)["blockers"]})
        self.assertEqual(non_side_changes(before_repl, tree(run_repl.path)), [])
        self.assertFalse((run_repl.path / "scratch" / "edit").exists())


# --------------------------------------------------------------------------
# Intent-based local routing (`--connect` / `--intent`) & schema/dispatch wiring (#10)
# --------------------------------------------------------------------------

class JobSchemaAndDispatchWiringTest(unittest.TestCase):
    def _req(self, operation: str, parameters: dict) -> dict:
        return {
            "schema": "kai.job-request/1",
            "request_id": "b" * 32,
            "run_id": "example",
            "operation": operation,
            "parameters": parameters,
        }

    def test_stage_sync_validates_maps_and_dispatches(self):
        req = job_schema.validate_request(
            self._req("stage.sync", {"label": "s1", "dry_run": True, "continue_edit": True, "allow_alias_fpid": True})
        )
        run = make_project_run(self, {"p.kicad_pcb": "(kicad_pcb)", "p.kicad_pro": PRO_TEXT}, name="20260101-000000-disp")
        captured = {}

        def fake_sync(ns, r):
            captured["ns"] = ns
            captured["run"] = r
            return 0

        with mock.patch.object(pcb, "cmd_sync", side_effect=fake_sync):
            rc = dispatch.execute_request(req, run_dir=run.path, timeout=120.0)
        self.assertEqual(rc, 0)
        self.assertEqual(captured["run"].path, run.path)
        self.assertEqual(
            (captured["ns"].pcb_cmd, captured["ns"].label, captured["ns"].dry_run,
             captured["ns"].continue_edit, captured["ns"].allow_alias_fpid, captured["ns"].timeout),
            ("sync", "s1", True, True, True, 120.0),
        )

    def test_stage_route_connect_and_intent_validate_map_and_dispatch(self):
        run = make_project_run(self, {"p.kicad_pcb": "(kicad_pcb)", "p.kicad_pro": PRO_TEXT}, name="20260101-000000-rdisp")

        # (a) --connect variant
        req_conn = job_schema.validate_request(
            self._req(
                "stage.route",
                {
                    "label": "r1",
                    "engine": "grid",
                    "board": {"kind": "edit", "ref": "placed"},
                    "connect": [["R1.1", "R2.1"]],
                    "margin": 3.0,
                    "pitch": 0.05,
                    "layers": ["F.Cu"],
                    "via": 0,
                    "width": 0.25,
                },
            )
        )
        seen = []
        with mock.patch.object(routing, "cmd_route", side_effect=lambda ns: (seen.append(ns), 0)[1]):
            self.assertEqual(dispatch.execute_request(req_conn, run_dir=run.path, timeout=300.0), 0)
        ns = seen[-1]
        self.assertEqual((ns.engine, ns.board, ns.label, ns.connect, ns.intent), ("grid", "edit:placed", "r1", [["R1.1", "R2.1"]], None))
        self.assertEqual((ns.margin, ns.pitch, ns.layers, ns.via, ns.width), (3.0, 0.05, ["F.Cu"], 0, 0.25))
        self.assertFalse(ns.allow_critical)

        # (b) --intent variant
        req_int = job_schema.validate_request(
            self._req(
                "stage.route",
                {
                    "label": "r2",
                    "engine": "grid",
                    "intent": "scratch/my-intent.json",
                    "via": 0,
                },
            )
        )
        with mock.patch.object(routing, "cmd_route", side_effect=lambda ns: (seen.append(ns), 0)[1]):
            self.assertEqual(dispatch.execute_request(req_int, run_dir=run.path), 0)
        ns2 = seen[-1]
        self.assertEqual((ns2.intent, ns2.connect, ns2.via), ("scratch/my-intent.json", None, 0))

        # (c) Invalid combinations rejected by job_schema.validate_request
        bad_params = [
            {"label": "b1", "engine": "grid", "connect": [["R1.1", "R2.1"]], "intent": "scratch/i.json"},
            {"label": "b2", "engine": "grid", "jobs": "scratch/j.json", "margin": 2.0},
            {"label": "b3", "engine": "freerouting", "connect": [["R1.1", "R2.1"]]},
            {"label": "b4", "engine": "grid", "intent": "../escape.json"},
            {"label": "b5", "engine": "grid", "connect": [["R1.1", "R2.1"]], "nets": ["A"]},
        ]
        for params in bad_params:
            with self.subTest(params=params), self.assertRaises(ValueError):
                job_schema.validate_request(self._req("stage.route", params))


@unittest.skipUnless(KICAD, "KiCad 10 (kicad-cli and its Python) is not installed")
class KicadRouteIntentLiveTest(unittest.TestCase):
    def _ensure_route_kernel(self):
        try:
            core.native_kernel("route")
        except core.NativeKernelError as exc:
            self.skipTest(f"registered native route kernel unavailable: {exc}")

    def test_connect_end_to_end_on_edit_board_produces_derived_edit_without_touching_work(self):
        self._ensure_route_kernel()
        board = kboard(
            kfp(1, "R1", 10, 10),
            kfp(2, "R2", 20, 10),
            kseg(0x100, "B", 15, 8, 15, 12),
            cutout=False,
        )
        run = make_project_run(
            self,
            {"p.kicad_pcb": board, "p.kicad_pro": PRO_TEXT},
            name="20260101-000000-intent-e2e",
            critical_nets={"B": {}},
        )
        edit.edit_prepare(run, "placed")
        placed_pcb = pcb_io.resolve_board(run, "edit:placed")
        placed_bytes = placed_pcb.read_bytes()
        work_bytes = run.project_files("work")["pcb"].read_bytes()

        rc, out, err = run_cli([
            "route", str(run.path),
            "--engine", "grid",
            "--board", "edit:placed",
            "--connect", "R1.1", "R2.1",
            "--margin", "4",
            "--pitch", "0.05",
            "--layers", "F.Cu",
            "--via", "0",
            "--label", "local-conn",
        ])
        self.assertEqual(rc, 0, err)
        rec = json.loads(out)
        self.assertEqual(rec["engine"], "grid")
        self.assertEqual(rec["compiled_from"], "connect")
        self.assertTrue(rec["route"]["ok"], rec["route"])
        self.assertEqual(rec["route"]["jobs"][0]["status"], "routed")
        jobs_path = Path(rec["jobs_file"])
        self.assertTrue(jobs_path.is_file())
        self.assertIn("route-intent-", jobs_path.parent.name)
        self.assertTrue(jobs_path.is_relative_to(run.path / "scratch" / "pcb"))
        compiled_doc = core.read_json(jobs_path)
        pcb_route_spec.validate_jobs(compiled_doc)

        derived_label = rec.get("derived_edit")
        self.assertTrue(derived_label, rec)
        self.assertNotEqual(derived_label, "placed")
        derived_pcb = pcb_io.resolve_board(run, f"edit:{derived_label}")
        self.assertTrue(derived_pcb.is_file())
        self.assertNotEqual(derived_pcb.read_bytes(), placed_bytes)
        # Neither work/ nor the source edit:placed copy was mutated.
        self.assertEqual(run.project_files("work")["pcb"].read_bytes(), work_bytes)
        self.assertEqual(placed_pcb.read_bytes(), placed_bytes)

    def test_intent_file_compilation_and_selector_net_critical_refusals(self):
        p_dup_a, p_dup_b, p_dup_2 = uid(0x8101), uid(0x8102), uid(0x8103)
        dup_pads = (
            f'(pad "1" smd roundrect (at -1.0 -0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 1 "A") (uuid "{p_dup_a}"))'
            f'(pad "1" smd roundrect (at -1.0 0.6) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 1 "A") (uuid "{p_dup_b}"))'
            f'(pad "2" smd roundrect (at 1.0 0.0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 3 "GND") (uuid "{p_dup_2}"))'
        )
        r3_pads = (
            f'(pad "1" smd roundrect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 0 "") (uuid "{uid(0x8111)}"))'
            f'(pad "2" smd roundrect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 2 "B") (uuid "{uid(0x8112)}"))'
        )
        r4_pads = (
            f'(pad "1" smd roundrect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 0 "") (uuid "{uid(0x8121)}"))'
            f'(pad "2" smd roundrect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") '
            f'(roundrect_rratio 0.25) (net 2 "B") (uuid "{uid(0x8122)}"))'
        )
        board = kboard(
            kfp(1, "R1", 10, 10),
            kfp(2, "R2", 20, 10),
            _board_fp(3, "J1", "Dup", "TestLib:DupPad", 15, 20, pads_sexpr=dup_pads),
            _board_fp(4, "R3", "10k", "TestLib:R_0402", 28, 10, pads_sexpr=r3_pads),
            _board_fp(5, "R4", "10k", "TestLib:R_0402", 34, 10, pads_sexpr=r4_pads),
            cutout=False,
        )
        run = make_project_run(
            self,
            {"p.kicad_pcb": board, "p.kicad_pro": PRO_TEXT},
            name="20260101-000000-intent-rules",
            critical_nets={"B": {}},
        )

        # (a) --intent FILE with --via 0, --pitch, --margin, --layers compiles valid kai.route-jobs/1.
        intent_file = run.path / "scratch" / "intent.json"
        intent_file.parent.mkdir(parents=True, exist_ok=True)
        intent_file.write_text(
            json.dumps(
                {
                    "schema": pcb_route_intent.INTENT_SCHEMA,
                    "defaults": {"margin": 4.0, "pitch": 0.05},
                    "connections": [{"id": "sig-a", "start": "R1.1", "goal": "R2.1"}],
                }
            ),
            encoding="utf-8",
        )
        jobs_path, doc = pcb_route_intent.compile_intent(
            run,
            selector="work",
            intent_path=intent_file,
            margin=3.0,
            pitch=0.1,
            layers=["F.Cu"],
            via_max=0,
        )
        self.assertTrue(jobs_path.is_file())
        self.assertEqual(doc["schema"], pcb_route_spec.JOBS_SCHEMA)
        pcb_route_spec.validate_jobs(doc)
        job = doc["jobs"][0]
        self.assertEqual(job["id"], "sig-a")
        self.assertEqual(job["net"], "A")
        self.assertEqual(job["layers"], ["F.Cu"])
        self.assertIsNone(job["via"])
        self.assertEqual(job["grid"]["pitch"], 0.1)
        # R1.1 at (10.5, 10) and R2.1 at (20.5, 10), pad half-width 0.3, margin 3.0 -> x in [7.2, 23.8]
        # snapped outward to integer micrometres (_snap_down_um / _snap_up_um).
        self.assertAlmostEqual(job["region"][0], 7.2, delta=0.002)
        self.assertAlmostEqual(job["region"][2], 23.8, delta=0.002)
        self.assertLessEqual(job["region"][0], 7.2)
        self.assertGreaterEqual(job["region"][2], 23.8)

        # (b) Ambiguous duplicate pad selector (J1.1) is refused, while exact pad UUID works.
        with self.assertRaises(ContractError) as amb_exc:
            pcb_route_intent.compile_intent(run, selector="work", connects=[("J1.1", "R1.1")])
        self.assertIn("ambiguous pad number", amb_exc.exception.reason)

        uuid_jobs_path, uuid_doc = pcb_route_intent.compile_intent(
            run, selector="work", connects=[(p_dup_a, "R1.1")], layers=["F.Cu"], via_max=0
        )
        self.assertTrue(uuid_jobs_path.is_file())
        pcb_route_spec.validate_jobs(uuid_doc)
        self.assertEqual(uuid_doc["jobs"][0]["start"]["item"].lower(), p_dup_a)

        # (c) Mismatched nets and empty/unnamed nets are refused.
        with self.assertRaises(ContractError) as diff_exc:
            pcb_route_intent.compile_intent(run, selector="work", connects=[("R1.1", "R1.2")])
        self.assertIn("different nets", diff_exc.exception.reason)

        with self.assertRaises(ContractError) as empty_exc:
            pcb_route_intent.compile_intent(run, selector="work", connects=[("R3.1", "R1.1")])
        self.assertIn("named net", empty_exc.exception.reason)

        # (d) Critical net without --allow-critical is refused before any routing / candidate creation.
        rc, _out, err = run_cli([
            "route", str(run.path),
            "--engine", "grid",
            "--connect", "R3.2", "R4.2",
            "--layers", "F.Cu",
            "--via", "0",
            "--label", "crit-refused",
        ])
        self.assertEqual(rc, 2)
        self.assertIn("critical nets ['B']", err)
        self.assertFalse((run.path / "candidates").exists())


class DualReviewRegressionTest(unittest.TestCase):
    """Targeted regression tests for every Phase 2 dual-review finding (advisor-3 & advisor-1)."""

    def test_malformed_intent_endpoint_objects_raise_contract_error(self):
        bad_specs = [
            {"item": uid(1), "pad": {"ref": "R1", "number": "1"}},
            {"pad": "R1.1"},
            {"item": 5},
            {"pad": {"ref": "R1", "number": 1}},
            {"item": uid(1), "extra": True},
        ]
        for bad in bad_specs:
            with self.subTest(bad=bad), self.assertRaises(ContractError):
                pcb_route_intent.parse_endpoint_spec(bad, "/connections/0/start")

    def test_validate_delta_rejects_fpid_fp_name_mismatch(self):
        geom = _synth_geometry()
        delta = {
            "schema": pcb_contract.DELTA_SCHEMA,
            "input_hashes": dict(geom["provenance"]["input_hashes"]),
            "new_nets": [],
            "operations": [{
                "op": "instantiate_footprint",
                "item": {
                    "ref": "R9", "value": "10k", "fpid": "TestLib:R_0402",
                    "path": "/" + uid(0x901), "pretty_dir": "C:/fake/TestLib.pretty",
                    "fp_name": "R_0603", "mod_sha256": "a" * 64,
                    "pos": [10.0, 10.0], "rotation": 0.0, "side": "F",
                    "fields": {}, "flags": {"dnp": False, "exclude_from_bom": False,
                                            "exclude_from_pos_files": False, "board_only": False},
                    "pad_nets": {},
                },
            }],
        }
        with self.assertRaisesRegex(ContractError, "fp_name must match"):
            pcb_contract.validate_delta(delta, geom)

    def test_preflight_blocks_missing_pad_board_only_collision_classes_variants_and_cross_fp_short(self):
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "proj"
            proj.mkdir()
            pretty = proj / "TestLib.pretty"
            pretty.mkdir()
            one_pad_mod = pretty / "OnePad.kicad_mod"
            one_pad_mod.write_text(
                '(footprint "OnePad" (version 20241229) (layer "F.Cu")\n'
                '  (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu"))\n)\n',
                encoding="utf-8",
            )
            edge_mod = pretty / "WithEdge.kicad_mod"
            edge_mod.write_text(
                '(footprint "WithEdge" (version 20241229) (layer "F.Cu")\n'
                '  (fp_line (start -1 -1) (end 1 -1) (layer "Edge.Cuts"))\n'
                '  (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu"))\n)\n',
                encoding="utf-8",
            )
            (proj / "fp-lib-table").write_text(
                '(fp_lib_table (version 7)\n'
                '  (lib (name "TestLib")(type "KiCad")(uri "${KIPRJMOD}/TestLib.pretty")(options "")(descr ""))\n)\n',
                encoding="utf-8",
            )
            fp_a, fp_b, fp_bo, fp_ex = uid(0x910), uid(0x911), uid(0x912), uid(0x913)
            p_a1, p_b1, p_ex1 = uid(0x920), uid(0x921), uid(0x922)
            geom = _synth_geometry(
                nets=["", "A", "B"],
                footprints=[
                    {"id": fp_a, "ref": "R1", "pos": [10.0, 10.0], "rotation": 0.0, "side": "F",
                     "courtyards": {"F.CrtYd": [], "B.CrtYd": []},
                     "reference_text": {"pos": [10.0, 8.0], "rotation": 0.0, "layer": "F.SilkS"},
                     "locked": False, "group": None},
                    {"id": fp_b, "ref": "R2", "pos": [10.0, 10.0], "rotation": 0.0, "side": "F",
                     "courtyards": {"F.CrtYd": [], "B.CrtYd": []},
                     "reference_text": {"pos": [10.0, 8.0], "rotation": 0.0, "layer": "F.SilkS"},
                     "locked": False, "group": None},
                    {"id": fp_bo, "ref": "FID1", "pos": [5.0, 5.0], "rotation": 0.0, "side": "F",
                     "courtyards": {"F.CrtYd": [], "B.CrtYd": []},
                     "reference_text": {"pos": [5.0, 3.0], "rotation": 0.0, "layer": "F.SilkS"},
                     "locked": False, "group": None},
                    {"id": fp_ex, "ref": "R3", "pos": [20.0, 10.0], "rotation": 0.0, "side": "F",
                     "courtyards": {"F.CrtYd": [], "B.CrtYd": []},
                     "reference_text": {"pos": [20.0, 8.0], "rotation": 0.0, "layer": "F.SilkS"},
                     "locked": False, "group": None},
                ],
                pads=[
                    # Overlapping pads across TWO DIFFERENT footprints R1 and R2!
                    _synth_pad(p_a1, fp_a, "1", "A", 10.0, 10.0, 1.0, 1.0),
                    _synth_pad(p_b1, fp_b, "1", "A", 10.2, 10.0, 1.0, 1.0),
                    _synth_pad(p_ex1, fp_ex, "1", "A", 20.0, 10.0, 1.0, 1.0),
                ],
            )
            sync_meta = {
                "schema": "kai.pcb-sync-meta/1",
                "kicad_version": "10.0.7",
                "footprints": [
                    {"id": fp_a, "ref": "R1", "value": "10k", "fpid": "TestLib:OnePad",
                     "path": "/" + uid(0x930), "sheetname": "/", "sheetfile": "p.kicad_sch",
                     "layer": "F.Cu", "pos": [10.0, 10.0], "rotation": 0.0, "locked": False,
                     "dnp": False, "exclude_from_bom": False, "exclude_from_pos_files": False,
                     "board_only": False, "is_net_tie": False, "fields": {"Datasheet": {"id": uid(0x940), "text": "", "visible": False}},
                     "pads": [{"id": p_a1, "number": "1", "net": "A", "geometry": "g", "clearance": None}]},
                    {"id": fp_b, "ref": "R2", "value": "10k", "fpid": "TestLib:OnePad",
                     "path": "/" + uid(0x931), "sheetname": "/", "sheetfile": "p.kicad_sch",
                     "layer": "F.Cu", "pos": [10.0, 10.0], "rotation": 0.0, "locked": False,
                     "dnp": False, "exclude_from_bom": False, "exclude_from_pos_files": False,
                     "board_only": False, "is_net_tie": False, "fields": {"Datasheet": {"id": uid(0x941), "text": "", "visible": False}},
                     "pads": [{"id": p_b1, "number": "1", "net": "A", "geometry": "g", "clearance": None}]},
                    {"id": fp_bo, "ref": "FID1", "value": "Fid", "fpid": "TestLib:OnePad",
                     "path": "/" + uid(0x932), "sheetname": "/", "sheetfile": "p.kicad_sch",
                     "layer": "F.Cu", "pos": [5.0, 5.0], "rotation": 0.0, "locked": False,
                     "dnp": False, "exclude_from_bom": False, "exclude_from_pos_files": False,
                     "board_only": True, "is_net_tie": False, "fields": {}, "pads": []},
                    {"id": fp_ex, "ref": "R3", "value": "10k", "fpid": "TestLib:OnePad",
                     "path": "/" + uid(0x933), "sheetname": "/", "sheetfile": "p.kicad_sch",
                     "layer": "F.Cu", "pos": [20.0, 10.0], "rotation": 0.0, "locked": False,
                     "dnp": False, "exclude_from_bom": False, "exclude_from_pos_files": False,
                     "board_only": False, "is_net_tie": False, "fields": {"Datasheet": {"id": uid(0x942), "text": "", "visible": False}},
                     "pads": [{"id": p_ex1, "number": "1", "net": "A", "geometry": "g", "clearance": None}]},
                ],
            }
            nl = {
                "variants": ["ALT_POP"],
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "TestLib:OnePad", "kiid_path": "/" + uid(0x930),
                     "kiid_paths": ["/" + uid(0x930)], "fields": {"Datasheet": ""}, "dnp": False,
                     "exclude_from_bom": False, "exclude_from_board": False, "exclude_from_pos_files": False,
                     "sheetname": "/", "sheetfile": "p.kicad_sch", "component_classes": []},
                    {"ref": "R2", "value": "10k", "footprint": "TestLib:OnePad", "kiid_path": "/" + uid(0x931),
                     "kiid_paths": ["/" + uid(0x931)], "fields": {"Datasheet": ""}, "dnp": False,
                     "exclude_from_bom": False, "exclude_from_board": False, "exclude_from_pos_files": False,
                     "sheetname": "/", "sheetfile": "p.kicad_sch", "component_classes": []},
                    {"ref": "FID1", "value": "Fid", "footprint": "TestLib:OnePad", "kiid_path": "/" + uid(0x932),
                     "kiid_paths": ["/" + uid(0x932)], "fields": {"Datasheet": ""}, "dnp": False,
                     "exclude_from_bom": False, "exclude_from_board": False, "exclude_from_pos_files": False,
                     "sheetname": "/", "sheetfile": "p.kicad_sch", "component_classes": []},
                    # Existing R3 has a connected pin "2" missing from OnePad footprint.
                    {"ref": "R3", "value": "10k", "footprint": "TestLib:OnePad", "kiid_path": "/" + uid(0x933),
                     "kiid_paths": ["/" + uid(0x933)], "fields": {"Datasheet": ""}, "dnp": False,
                     "exclude_from_bom": False, "exclude_from_board": False, "exclude_from_pos_files": False,
                     "sheetname": "/", "sheetfile": "p.kicad_sch", "component_classes": []},
                    # New R4 has static component class DCDC_20V.
                    {"ref": "R4", "value": "10k", "footprint": "TestLib:OnePad", "kiid_path": "/" + uid(0x934),
                     "kiid_paths": ["/" + uid(0x934)], "fields": {"Datasheet": ""}, "dnp": False,
                     "exclude_from_bom": False, "exclude_from_board": False, "exclude_from_pos_files": False,
                     "sheetname": "/", "sheetfile": "p.kicad_sch", "component_classes": ["DCDC_20V"]},
                    # New R5 uses Edge.Cuts footprint template.
                    {"ref": "R5", "value": "10k", "footprint": "TestLib:WithEdge", "kiid_path": "/" + uid(0x935),
                     "kiid_paths": ["/" + uid(0x935)], "fields": {"Datasheet": ""}, "dnp": False,
                     "exclude_from_bom": False, "exclude_from_board": False, "exclude_from_pos_files": False,
                     "sheetname": "/", "sheetfile": "p.kicad_sch", "component_classes": []},
                    # New R6 connects pin "2" missing from OnePad template.
                    {"ref": "R6", "value": "10k", "footprint": "TestLib:OnePad", "kiid_path": "/" + uid(0x936),
                     "kiid_paths": ["/" + uid(0x936)], "fields": {"Datasheet": ""}, "dnp": False,
                     "exclude_from_bom": False, "exclude_from_board": False, "exclude_from_pos_files": False,
                     "sheetname": "/", "sheetfile": "p.kicad_sch", "component_classes": []},
                ],
                "nets": [
                    {"name": "A", "nodes": [{"ref": "R1", "pin": "1"}, {"ref": "R3", "pin": "1"}, {"ref": "R6", "pin": "1"}]},
                    {"name": "B", "nodes": [{"ref": "R2", "pin": "1"}, {"ref": "R3", "pin": "2"}, {"ref": "R6", "pin": "2"}]},
                ],
            }
            plan = pcb_sync._compute_plan(
                selector="work", proj_dir=proj, pro_path=None, sch=proj / "p.kicad_sch", pcb=proj / "p.kicad_pcb",
                hashes=geom["provenance"]["input_hashes"], nl=nl, geometry=geom, sync_meta=sync_meta,
                net_tie_groups={}, routed_pads={},
            )
            kinds = {b["kind"] for b in plan.blockers}
            self.assertIn("unsupported_component_variants", kinds)
            self.assertIn("board_only_path_collision", kinds)
            self.assertIn("unsupported_component_class", kinds)
            self.assertIn("footprint_outline_modification", kinds)
            self.assertIn("missing_footprint_pad", kinds)
            self.assertIn("net_tie_conflict", kinds)
            short_blocker = next(b for b in plan.blockers if b["kind"] == "net_tie_conflict")
            self.assertTrue(any(hit["cross_footprint"] for hit in short_blocker["shorts"]))

    def test_incomplete_connectivity_fails_closed(self):
        geom = _synth_geometry()
        with mock.patch.object(pcb_connectivity, "connectivity",
                               return_value={"ok": False, "completeness": "timed_out",
                                             "errors": [{"path": "/budget", "reason": "timeout"}], "data": None}):
            with self.assertRaisesRegex(pcb_build.BuildError, "connectivity analysis incomplete"):
                pcb_sync._routed_pad_map(geom)

    def test_occupied_offboard_staging_slots_never_superimpose(self):
        geom = _synth_geometry(
            footprints=[
                {"id": uid(0x950), "ref": "R1", "pos": [40.0, 0.0], "rotation": 0.0, "side": "F",
                 "courtyards": {"F.CrtYd": [], "B.CrtYd": []},
                 "reference_text": {"pos": [40.0, -2.0], "rotation": 0.0, "layer": "F.SilkS"},
                 "locked": False, "group": None},
            ],
        )
        # Outline is [0..30, 0..30], so first nominal staging slot is (40.0, 0.0) which is occupied by R1!
        positions = pcb_sync._placement_positions(geom, 2)
        self.assertEqual(len(positions), 2)
        self.assertNotEqual(positions[0], [40.0, 0.0])
        self.assertNotEqual(positions[0], positions[1])

    @unittest.skipUnless(KICAD, "KiCad 10 CLI/Python required")
    def test_escaped_slash_net_sheet_meta_corrupt_sibling_duplicate_nc_and_no_outline_live(self):
        """Live KiCad 10 test:
        - Escaped net name `/VPP/MCLR` -> `/VPP{slash}MCLR` syncs & is idempotent on 2nd run
        - `sheetname`/`sheetfile` populated on instantiated & existing footprints
        - Corrupt sibling `.kicad_mod` in `.pretty` does NOT break isolated `FootprintLoad`
        - Duplicate NC pads receive distinct suffixes (`unconnected-...`, `unconnected-..._1`) with `pintype`,
          yielding 0 parity AND 0 unconnected items
        - Locked footprint DNP-only edit reports `metadata_changes` and `locked_metadata_changes`
        - Blank board with NO `Edge.Cuts` outline supports initial footprint staging
        - Outside-tree `Sheetfile` is blocked (`schematic_outside_tree`) before invoking kicad-cli
        """
        root_u, sym_r1, sym_dup = uid(0x9601), uid(0x9611), uid(0x9612)
        sch_text = _sch_doc(
            root_u,
            [_lib_sym_r()],
            [
                _sch_symbol("Local:R", "R1", "10k", "TestLib:R_0402", sym_r1, 50, 50,
                            pin_seed=0x9620, root_uuid=root_u),
                _sch_label("VPP/MCLR", 50, 47.46, uid(0x9628)),
                _sch_label("GND", 50, 52.54, uid(0x9629)),
                _sch_symbol("Local:R", "R_NC", "1k", "TestLib:DupPad", sym_dup, 80, 50,
                            pin_seed=0x9630, root_uuid=root_u),
                f'  (no_connect (at 80 47.46) (uuid "{uid(0x9638)}"))',
                f'  (no_connect (at 80 52.54) (uuid "{uid(0x9639)}"))',
            ],
        )
        # Include a corrupt sibling `.kicad_mod` inside TestLib.pretty to prove isolated loading works!
        files = {
            "p.kicad_pcb": kboard(cutout=False),
            "p.kicad_pro": PRO_TEXT,
            "p.kicad_sch": sch_text,
            **lib_files(),
            "TestLib.pretty/ZZZ_CorruptSibling.kicad_mod": "(footprint BROKEN (((",
        }
        run = make_project_run(self, files, name="20260101-000000-dualrev")
        out1 = pcb_sync.sync(run, "s1")
        self.assertTrue(out1.ok, out1.plan.blockers)
        self.assertTrue(out1.changed)
        self.assertEqual(out1.parity["parity_count"], 0, out1.parity)
        # Duplicate NC pads MUST NOT create a spurious unconnected ratsnest!
        self.assertEqual(out1.parity["unconnected_count"], 0, out1.parity)

        edit_pcb = pcb_io.resolve_board(run, "edit:s1")
        meta = read_sync_meta(edit_pcb)
        by_ref = {fp["ref"]: fp for fp in meta["footprints"]}
        self.assertEqual(by_ref["R1"]["sheetname"], "/")
        self.assertEqual(by_ref["R1"]["sheetfile"], "p.kicad_sch")
        r1_nets = {p["number"]: p["net"] for p in by_ref["R1"]["pads"]}
        self.assertEqual(r1_nets["1"], "VPP{slash}MCLR")
        self.assertEqual(r1_nets["2"], "GND")
        dup_p1 = [p for p in by_ref["R_NC"]["pads"] if p["number"] == "1"]
        self.assertEqual(len(dup_p1), 2)
        self.assertEqual(len({p["net"] for p in dup_p1}), 2)
        self.assertTrue(all("no_connect" in p["pintype"] for p in dup_p1))

        # 2nd consecutive sync with escaped `/` net and duplicate NC pads is 0-op idempotent!
        out2 = pcb_sync.sync(run, "s1", continue_edit=True)
        self.assertTrue(out2.ok, out2.plan.blockers)
        self.assertFalse(out2.changed)
        self.assertTrue(out2.idempotent)
        self.assertEqual(len(out2.plan.delta["operations"]), 0)

        # Locked footprint DNP-only change reports metadata_changes + locked_metadata_changes.
        pcb_txt = edit_pcb.read_text(encoding="utf-8")
        edit_pcb.write_text(pcb_txt.replace('(footprint "TestLib:R_0402"', '(footprint "TestLib:R_0402" (locked yes)', 1),
                            encoding="utf-8")
        edit_sch = edit_pcb.with_suffix(".kicad_sch")
        edit_sch.write_text(sch_text.replace('(dnp no)', '(dnp yes)', 1), encoding="utf-8")
        out3 = pcb_sync.sync(run, "s1", continue_edit=True)
        self.assertTrue(out3.ok, out3.plan.blockers)
        self.assertTrue(out3.changed)
        self.assertTrue(out3.build.metadata_changes)
        self.assertEqual(len(out3.build.locked_metadata_changes), 1)
        self.assertTrue(any("locked footprint metadata changed" in w for w in out3.warnings))

        # Blank board WITHOUT Edge.Cuts supports initial footprint staging.
        blank_no_outline = (
            '(kicad_pcb (version 20241229) (generator "pcbnew") (generator_version "10.0")\n'
            '  (general (thickness 1.6)) (paper "A4")\n'
            '  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "")\n)\n'
        )
        run_no_edge = make_project_run(
            self,
            {"p.kicad_pcb": blank_no_outline, "p.kicad_pro": PRO_TEXT, "p.kicad_sch": sch_text, **lib_files()},
            name="20260101-000000-noedge",
        )
        out_ne = pcb_sync.sync(run_no_edge, "init")
        self.assertTrue(out_ne.ok, out_ne.plan.blockers)
        self.assertTrue(out_ne.changed)

        # Outside-tree Sheetfile is blocked before invoking kicad-cli.
        escaped_sch = _sch_doc(
            root_u,
            [_lib_sym_r()],
            [
                f'  (sheet (at 20 20) (size 10 10) (uuid "{uid(0x9699)}")\n'
                f'    (property "Sheetname" "Ext" (at 20 19 0) (effects (font (size 1.27 1.27))))\n'
                f'    (property "Sheetfile" "../../outside-secret.kicad_sch" (at 20 31 0) (effects (font (size 1.27 1.27))))\n'
                f'  )',
            ],
        )
        run_esc = make_project_run(
            self,
            {"p.kicad_pcb": kboard(cutout=False), "p.kicad_pro": PRO_TEXT, "p.kicad_sch": escaped_sch, **lib_files()},
            name="20260101-000000-escapesch",
        )
        out_esc = pcb_sync.sync(run_esc, "esc")
        self.assertFalse(out_esc.ok)
        self.assertEqual(out_esc.exit_code, 2)
        self.assertEqual([b["kind"] for b in out_esc.plan.blockers], ["schematic_outside_tree"])

    @unittest.skipUnless(KICAD, "KiCad 10 required")
    def test_allow_alias_fpid_proven_equivalence_and_refusals(self):
        """Live KiCad 10 test: --allow-alias-fpid rebinds proven-equivalent aliases in place (preserving UUIDs,
        B.Cu, 37 deg rotation, ref placement, copper/nets) and refuses locked or physically differing templates."""
        root_u = uid(0x9800)
        sym_r1 = uid(0x9801)
        fp_table = (
            '(fp_lib_table\n'
            '  (version 7)\n'
            '  (lib (name "LibA") (type "KiCad") (uri "${KIPRJMOD}/LibA.pretty") (options "") (descr ""))\n'
            '  (lib (name "LibB") (type "KiCad") (uri "${KIPRJMOD}/LibB.pretty") (options "") (descr ""))\n'
            ')\n'
        )
        crtyd_a = (
            '  (fp_rect (start -1.0 -0.5) (end 1.0 0.5) (stroke (width 0.05) (type solid)) '
            '(fill none) (layer "F.CrtYd"))\n'
        )
        crtyd_big = (
            '  (fp_rect (start -2.0 -1.0) (end 2.0 1.0) (stroke (width 0.05) (type solid)) '
            '(fill none) (layer "F.CrtYd"))\n'
        )
        mod_alias = (
            '(footprint "R_0402"\n'
            '  (version 20240108) (generator "kai_test") (layer "F.Cu") (attr smd)\n'
            '  (fp_text reference "REF**" (at 0 -1.4) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
            '  (fp_text value "R_0402" (at 0 1.4) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
            + crtyd_a +
            '  (pad "1" smd roundrect (at -0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
            '  (pad "2" smd roundrect (at 0.5 0) (size 0.6 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25))\n'
            ')\n'
        )
        mod_diff_size = mod_alias.replace('(size 0.6 0.5)', '(size 0.8 0.5)', 1)
        mod_diff_crtyd = mod_alias.replace(crtyd_a, crtyd_big)
        mod_diff_mask = mod_alias.replace('(layers "F.Cu" "F.Paste" "F.Mask")', '(layers "F.Cu" "F.Mask")', 1)

        def make_sch(target_fpid: str) -> str:
            return _sch_doc(
                root_u,
                [_lib_sym_r()],
                [
                    _sch_symbol("Local:R", "R1", "10k", target_fpid, sym_r1, 50, 50,
                                pin_seed=0x9810, root_uuid=root_u),
                    f'  (global_label "NET_A" (shape passive) (at 50 47.46 0) (effects (font (size 1.27 1.27))) (uuid "{uid(0x9820)}"))',
                    f'  (global_label "GND" (shape passive) (at 50 52.54 0) (effects (font (size 1.27 1.27))) (uuid "{uid(0x9821)}"))',
                ],
            )

        # Build initial board by instantiating LibA:R_0402 via sync, then placing it on B.Cu rotated 37 deg with custom ref text!
        files = {
            "p.kicad_pcb": kboard(cutout=False),
            "p.kicad_pro": PRO_TEXT,
            "p.kicad_sch": make_sch("LibA:R_0402"),
            "fp-lib-table": fp_table,
            "LibA.pretty/R_0402.kicad_mod": mod_alias,
            "LibB.pretty/R_0402.kicad_mod": mod_alias.replace('(at 0 1.4)', '(at 0 1.6)'),
            "LibB.pretty/R_0402_DiffSize.kicad_mod": mod_diff_size,
            "LibB.pretty/R_0402_DiffCrtYd.kicad_mod": mod_diff_crtyd,
            "LibB.pretty/R_0402_DiffMask.kicad_mod": mod_diff_mask,
        }
        run = make_project_run(self, files, name="20260101-000000-alias")
        out_init = pcb_sync.sync(run, "init")
        self.assertTrue(out_init.ok, out_init.plan.blockers)
        init_pcb = pcb_io.resolve_board(run, "edit:init")
        # Flip R1 to B.Cu, rotate 37 deg, and move Reference text off-default; copy into work/ as our clean baseline.
        script = (
            "import pcbnew, sys\n"
            "b = pcbnew.LoadBoard(sys.argv[1])\n"
            "fp = next(iter(b.GetFootprints()))\n"
            "fp.SetPosition(pcbnew.VECTOR2I_MM(20.0, 15.0))\n"
            "fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)\n"
            "fp.SetOrientationDegrees(37.0)\n"
            "fp.Reference().SetPosition(pcbnew.VECTOR2I_MM(22.5, 13.0))\n"
            "pcbnew.SaveBoard(sys.argv[2], b, True)\n"
        )
        work_pcb = run.project_files("work")["pcb"]
        rc_p, _o, err_p, _ = core.run_cmd([core.KICAD_PY, "-c", script, init_pcb, work_pcb], timeout=120)
        self.assertEqual(rc_p, 0, err_p)
        run.record_work_pcb()

        before_meta = read_sync_meta(work_pcb)["footprints"][0]
        self.assertEqual(before_meta["fpid"], "LibA:R_0402")
        self.assertEqual(before_meta["layer"], "B.Cu")
        self.assertAlmostEqual(before_meta["rotation"], 37.0, places=2)
        work_sch = run.project_files("work")["sch"]

        # 1. Default sync (without --allow-alias-fpid) MUST still block FPID change.
        work_sch.write_text(make_sch("LibB:R_0402"), encoding="utf-8")
        out_blk = pcb_sync.sync(run, "blk-default", dry_run=True)
        self.assertFalse(out_blk.ok)
        self.assertEqual(out_blk.exit_code, 2)
        self.assertEqual([b["kind"] for b in out_blk.plan.blockers], ["footprint_replacement_deferred"])

        # 2. Differing pad size, courtyard, or mask/paste layer MUST be refused even with --allow-alias-fpid.
        for bad_fpid, expected_reason in (
            ("LibB:R_0402_DiffSize", "pad_geometry_mismatch"),
            ("LibB:R_0402_DiffCrtYd", "courtyard_mismatch"),
            ("LibB:R_0402_DiffMask", "pad_mask_paste_layers_mismatch"),
        ):
            with self.subTest(bad_fpid=bad_fpid):
                work_sch.write_text(make_sch(bad_fpid), encoding="utf-8")
                out_bad = pcb_sync.sync(run, "bad-" + expected_reason[:12], dry_run=True, allow_alias_fpid=True)
                self.assertFalse(out_bad.ok)
                self.assertEqual(out_bad.exit_code, 2)
                self.assertEqual(out_bad.plan.blockers[0]["kind"], "footprint_replacement_deferred")
                self.assertIn(expected_reason, out_bad.plan.blockers[0]["alias_mismatch_reasons"])

        # 3. Locked footprint MUST be refused even when template is identical.
        work_sch.write_text(make_sch("LibB:R_0402"), encoding="utf-8")
        orig_pcb_text = work_pcb.read_text(encoding="utf-8")
        work_pcb.write_text(orig_pcb_text.replace('(footprint "LibA:R_0402"', '(footprint "LibA:R_0402" (locked yes)', 1),
                            encoding="utf-8")
        run.record_work_pcb()
        out_lck = pcb_sync.sync(run, "bad-locked", dry_run=True, allow_alias_fpid=True)
        self.assertFalse(out_lck.ok)
        self.assertIn("footprint_locked", out_lck.plan.blockers[0]["alias_mismatch_reasons"])
        work_pcb.write_text(orig_pcb_text, encoding="utf-8")
        run.record_work_pcb()

        # 4. Unlocked proven-equivalent alias on B.Cu at 37 deg succeeds via in-place footprint_fpid!
        out_ok = pcb_sync.sync(run, "rebind1", allow_alias_fpid=True)
        self.assertTrue(out_ok.ok, out_ok.plan.blockers)
        self.assertTrue(out_ok.changed)
        self.assertEqual(out_ok.parity["parity_count"], 0, out_ok.parity)
        rebound_pcb = pcb_io.resolve_board(run, "edit:rebind1")
        after_meta = read_sync_meta(rebound_pcb)["footprints"][0]
        self.assertEqual(after_meta["fpid"], "LibB:R_0402")
        self.assertEqual(after_meta["id"], before_meta["id"])
        self.assertEqual([p["id"] for p in after_meta["pads"]], [p["id"] for p in before_meta["pads"]])
        self.assertEqual(after_meta["layer"], "B.Cu")
        self.assertAlmostEqual(after_meta["rotation"], 37.0, places=2)
        self.assertEqual(after_meta["pos"], before_meta["pos"])
        # Verify Reference text position was untouched on reload.
        chk_ref = (
            "import json, pcbnew, sys\n"
            "b = pcbnew.LoadBoard(sys.argv[1])\n"
            "fp = next(iter(b.GetFootprints()))\n"
            "p = fp.Reference().GetPosition()\n"
            "print(json.dumps([round(p.x/1e6, 3), round(p.y/1e6, 3)]))\n"
        )
        rc_r, out_r, err_r, _ = core.run_cmd([core.KICAD_PY, "-c", chk_ref, rebound_pcb], timeout=120)
        self.assertEqual(rc_r, 0, err_r)
        self.assertEqual(json.loads(out_r.strip()), [22.5, 13.0])

        # 5. Second consecutive sync on the rebound copy is 0-op idempotent!
        out_idem = pcb_sync.sync(run, "rebind1", continue_edit=True, allow_alias_fpid=True)
        self.assertTrue(out_idem.ok, out_idem.plan.blockers)
        self.assertFalse(out_idem.changed)
        self.assertTrue(out_idem.idempotent)
        self.assertEqual(len(out_idem.plan.delta["operations"]), 0)


if __name__ == "__main__":
    unittest.main()
