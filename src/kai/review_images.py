"""Render a complete hierarchy in one pass and match every SVG to a netlist sheet instance."""
from __future__ import annotations

import math
import re
import secrets
import time
import xml.etree.ElementTree as ET

from . import core, kicli
from .run import Run


LAYER_PRESETS = {
    "default": "F.Cu,B.Cu,Edge.Cuts,F.SilkS,B.SilkS,F.Mask,B.Mask",
    "copper": "F.Cu,B.Cu,Edge.Cuts",
    "assembly": "F.Cu,B.Cu,Edge.Cuts,F.SilkS,B.SilkS",
    "front": "F.Cu,Edge.Cuts,F.SilkS,F.Mask",
    "back": "B.Cu,Edge.Cuts,B.SilkS,B.Mask",
}


def add_options(parser):
    parser.add_argument("--board", help="capture this PCB instead of sheets (work, original, edit:LABEL, candidate:ID)")
    parser.add_argument("--layers", help="board only: default, copper, assembly, front, back or a layer CSV")
    parser.add_argument("--max-size-px", type=int, help="maximum PNG dimension (1..4096)")
    parser.add_argument("--black-and-white", action="store_true")
    parser.add_argument("--theme", help="KiCad color theme name")


def _source(run):
    from .export import work_files
    work = work_files(run)
    if work["outside_work"] or not work["pro"]["sha256"] or not all(
            sheet["sha256"] for sheet in work["schematic_sheets"]):
        raise ValueError("missing or external schematic input")
    return {"project": work["pro"], "sheets": work["schematic_sheets"]}


def _options(a):
    if a.max_size_px is not None and not 1 <= a.max_size_px <= 4096:
        core.die("--max-size-px must be between 1 and 4096")
    if a.theme is not None and not re.fullmatch(r"[\w][\w .()-]{0,127}", a.theme):
        core.die("expected a KiCad color theme name")
    if a.layers is not None and a.board is None:
        core.die("--layers requires --board")
    layers = []
    if a.board is not None:
        text = LAYER_PRESETS.get(a.layers, a.layers) if a.layers is not None else LAYER_PRESETS["default"]
        layers = [s.strip() for s in text.split(",")]
        if (len(layers) > 128 or len(set(layers)) != len(layers)
                or any(not re.fullmatch(r"[\w][\w .()-]{0,63}", s) for s in layers)):
            core.die("expected a layer preset or comma-separated KiCad layer names")
    return {"board": a.board, "layers": layers, "max_size_px": a.max_size_px,
            "theme": a.theme, "black_and_white": a.black_and_white}


def _export(run, kind, dest, options=None, board=None):
    args = ["pcb" if board else "sch", "export", kind]
    if kind == "netlist":
        args.extend(["--format", "kicadxml"])
    else:
        if board:
            args.extend(["--layers", ",".join(options["layers"]), "--page-size-mode", "2", "--mode-single"])
        if options["black_and_white"]:
            args.append("--black-and-white")
        if options["theme"]:
            args.extend(["--theme", options["theme"]])
    rec = kicli.execute(run, [*args, "--output", str(dest), str(board or run.project_files()["sch"])], timeout=600)
    if rec.get("project_files_changed"):
        raise ValueError(f"project changed during {kind} export")
    if rec["rc"] == 124:
        raise TimeoutError(f"{kind} export timed out")
    if rec["rc"] != 0:
        raise ValueError(f"{kind} export failed (rc={rec['rc']}): {rec['stderr'][:400]}")


def _expected(sheets, stem):
    # Do not use --pages separately. Some KiCad 10 builds return the root image repeatedly.
    expected, paths = {}, set()
    for sheet in sheets:
        name = sheet["name"]
        instance = sheet["tstamps"]
        if not instance or instance in paths or not name.startswith("/") or not name.endswith("/"):
            raise ValueError(f"ambiguous sheet instance: {sheet}")
        paths.add(instance)
        # KiCad flattens the sheet name hierarchy with hyphens. Only compare file names.
        filename = stem + name.rstrip("/").replace("/", "-") + ".svg"
        if filename.casefold() in expected:
            raise ValueError(f"ambiguous SVG filename: {filename}")
        expected[filename.casefold()] = sheet
    if "/" not in paths:
        raise ValueError("missing schematic root in exported netlist")
    return expected


def _dimensions(data, limit=None):
    svg = ET.fromstring(data)
    if svg.tag not in ("svg", "{http://www.w3.org/2000/svg}svg"):
        raise ValueError("expected an SVG document")
    _, _, width, height = map(float, svg.get("viewBox", "").replace(",", " ").split())
    if not all(math.isfinite(n) and n > 0 for n in (width, height)):
        raise ValueError("invalid SVG viewBox")
    if limit is not None:
        # Match the pinned provider's two-pass sizing without allocating
        # its potentially enormous 4096-wide intermediate PNG.
        w, h = 4096, round(4096 * height / width)
        scale = limit / max(w, h)
        return max(1, int(w * scale)), max(1, int(h * scale))
    scale = 2400 / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _artifact(run, path):
    if not core.inside_unlinked(path, run.path) or core.entry_problem(path) or not path.is_file():
        raise ValueError(f"unsafe or missing result: {path.name}")
    return {"path": path.relative_to(run.path).as_posix(), "sha256": core.sha256_file(path),
            "bytes": path.stat().st_size}


def _render(run, root, manifest):
    from .schematic import parse_netlist

    xml = root / "sheets.xml"
    _export(run, "netlist", xml)
    manifest["netlist"] = _artifact(run, xml)
    expected = _expected(parse_netlist(xml)["sheets"], run.project_files()["sch"].stem)
    if len(expected) < len(manifest["inputs"]["sheets"]):
        raise ValueError("netlist omits one or more referenced schematic sheets")
    svg_dir = root / "svg"
    svg_dir.mkdir()
    _export(run, "svg", svg_dir, manifest["options"])
    if not core.inside_unlinked(svg_dir, root):
        raise ValueError("unsafe SVG directory")
    files = {p.name.casefold(): p for p in svg_dir.iterdir()}
    _convert(run, root, manifest, files, expected)


def layer_aliases(board):
    """{canonical or user layer name: {canonical names}} of a board's layer table."""
    from .library import _children, parse_sexpr

    root, _ = parse_sexpr(board.read_text(encoding="utf-8-sig"))
    tables = _children(root, "layers")
    if not root or root[0] != "kicad_pcb" or len(tables) != 1:
        raise ValueError("missing or ambiguous board layer table")
    aliases = {}
    for row in tables[0][1:]:
        if not isinstance(row, list) or len(row) < 3 or not isinstance(row[1], str):
            raise ValueError("invalid board layer entry")
        for label in (row[1], *row[3:4]):
            if isinstance(label, str):
                aliases.setdefault(label, set()).add(row[1])
    return aliases


def _board_layers(board, requested):
    """KiCad can silently skip a bad layer and still export the rest with rc=0."""
    aliases, resolved = layer_aliases(board), []
    for name in requested:
        matches = aliases.get(name, set())
        if len(matches) != 1:
            raise ValueError(f"unknown or ambiguous board layer: {name}")
        layer, = matches
        if layer in resolved or not re.fullmatch(r"[\w][\w .()-]{0,63}", layer):
            raise ValueError(f"duplicate or unsupported board layer: {name}")
        resolved.append(layer)
    return resolved


def _board(run, root, manifest):
    from . import pcb_io
    opts = manifest["options"]
    source = pcb_io.resolve_board(run, opts["board"])
    hashes = manifest["inputs"] = pcb_io.input_hashes(run, source)
    staged = root / "inputs" / source.name
    for key, suffix in (("board", ".kicad_pcb"), ("project", ".kicad_pro"), ("rules", ".kicad_dru")):
        if hashes[key]:
            core.copy_file(source.with_suffix(suffix), staged.with_suffix(suffix))
    pcb_io.check_input_hashes(run, staged, hashes)
    opts["requested_layers"] = opts["layers"]
    opts["layers"] = _board_layers(staged, opts["requested_layers"])
    svg = root / "board.svg"
    _export(run, "svg", svg, opts, board=staged)
    _convert(run, root, manifest, {svg.name: svg}, {svg.name: {"name": source.name}})
    pcb_io.check_input_hashes(run, staged, hashes)
    if pcb_io.resolve_board(run, opts["board"]) != source or pcb_io.input_hashes(run, source) != hashes:
        raise ValueError("board inputs changed during rendering")


def _convert(run, root, manifest, files, expected):
    from .pcb_render import _load_cairosvg, _png_dimensions
    errors = manifest["errors"]
    for name in sorted(files.keys() - expected.keys()):
        errors.append(f"unexpected file: {name}")
    cairo = None
    if "png" in manifest["formats"]:
        try:
            cairo = _load_cairosvg()
            manifest["png_renderer"] = f"CairoSVG {cairo.__version__}"
        except (ImportError, OSError, AttributeError) as exc:
            cairo = None
            errors.append(f"PNG renderer unavailable: {exc}. Install render-cairo or pass --formats svg")
    for i, (name, sheet) in enumerate(expected.items(), 1):
        row = {**sheet, "files": {}, "complete": False}
        manifest["sheets"].append(row)
        if name not in files:
            errors.append(f"{sheet['name']}: missing {name}")
            continue
        svg = files[name]
        try:
            meta = _artifact(run, svg)
            data = svg.read_bytes()
            width, height = _dimensions(data, manifest["options"]["max_size_px"])
            row["files"]["svg"] = meta
            if cairo:
                # KiCad leaves out the base64 padding of embedded bitmaps, which CairoSVG refuses.
                data = re.sub(rb'base64,([A-Za-z0-9+/\s]+)"',
                              lambda m: m[0][:-1] + b"=" * (-len(b"".join(m[1].split())) % 4) + b'"', data)
                png = cairo.svg2png(bytestring=data, output_width=width, output_height=height)
                if _png_dimensions(png) != (width, height):
                    raise ValueError("rasterizer returned wrong dimensions")
                filename = "board.png" if manifest["kind"] == "pcb" else f"sheet-{i:04d}.png"
                path = core.fresh_output(root / filename, run.path)
                core.write_bytes(path, png)
                row["files"]["png"] = {**_artifact(run, path), "width_px": width, "height_px": height}
            row["complete"] = set(row["files"]) == set(manifest["formats"])
        except Exception as exc:
            # Individual Cairo backends have different failure types. Preserve other sheet results.
            errors.append(f"{sheet['name']}: {exc}")


def cmd_images(a):
    from .diagnostic_calls import exception_kind, record
    started, clock = time.time(), time.perf_counter()
    run = Run.resolve(a.run)
    options = _options(a)
    kind = "pcb" if a.board is not None else "schematic"
    if kind == "pcb" and options["max_size_px"] is None:
        options["max_size_px"] = 1568
    root = run.path / "scratch" / "review" / secrets.token_hex(16)
    if not core.inside_unlinked(root, run.path):
        core.die("unsafe review output folder")
    root.mkdir(parents=True)
    manifest = {"schema": "kai.review-images/1", "diagnostic_only": True, "formats": a.formats.split(","),
                "kind": kind, "options": options, "sheets": [], "errors": []}
    error_kind = "incomplete"
    try:
        if kind == "pcb":
            _board(run, root, manifest)
        else:
            manifest["inputs"] = _source(run)
            _render(run, root, manifest)
            if manifest["inputs"] != _source(run):
                manifest["errors"].append("schematic inputs changed during rendering")
    except (OSError, ValueError, ET.ParseError, kicli.Refused) as exc:
        if isinstance(exc, OSError):
            error_kind = exception_kind(exc)
        manifest["errors"].append(str(exc))
    ok = bool(manifest["sheets"]) and not manifest["errors"] and all(s["complete"] for s in manifest["sheets"])
    manifest["complete"] = ok
    path = core.fresh_output(root / "manifest.json", run.path)
    core.write_json(path, manifest)
    result = {"complete": ok, "kind": kind, "diagnostic_only": True, "manifest": _artifact(run, path),
              "instances": len(manifest["sheets"]), "rendered": sum(s["complete"] for s in manifest["sheets"]),
              "errors": manifest["errors"][:10], "error_count": len(manifest["errors"])}
    name = "screenshot_board" if kind == "pcb" else "screenshot_schematic"
    call = record(name, started, time.perf_counter() - clock, None if ok else error_kind)
    run.journal("review-images", calls=[call], **result)
    core.print_json(result)
    return 0 if ok else 1
