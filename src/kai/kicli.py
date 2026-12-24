"""`kai cli`: kicad-cli bound to a run.

Agents never run kicad-cli directly on a project: this runner allows only reading and exporting
subcommands, runs them through core.run_cmd (run-local config, cache and temp folders, closed stdin) with
the run's work project folder as cwd, and checks every argument before anything starts:

- inputs (the positional file, --drawing-sheet) must lie below <run>/work/ or <run>/scratch/ and not be
  hard links; the files kicad-cli writes beside a loaded board (<stem>.kicad_prl, the lock file) must not be
  links or hard links;
- outputs (-o/--output, drill --report-path, VRML --models-dir) must lie below <run>/scratch/ (exports/ is
  written only by `kai export`) and be new: an output file must not exist, an output folder must not exist or
  be empty (kicad-cli writes files and folders inside it, in place and through links);
- no symlink or junction on the way; no '$', '%' or leading '~' (kicad-cli expands variables in paths); no
  NTFS stream (':' after the drive) or reserved device name in any path component;
- every option value, given as `--opt value` or `--opt=value`, must be non-empty and not start with '-'
  unless it is a number (kicad-cli's parser would read it as another option); -D/--define-var must not set
  KIPRJMOD or a path-like value.

Relative paths are resolved against the cwd (VRML --models-dir against the output file's folder, as
kicad-cli does) and passed to kicad-cli as absolute paths, so kicad-cli writes exactly where was checked.
Options are checked against kicad-cli 10.0.7's help per subcommand; unknown options are refused.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from .core import KICAD_CLI, die, inside_unlinked, is_link, run_cmd
from .edit import WIN_DEVICE_RE
from .run import Run, _walk

OUTPUT_ROOT = "scratch"
INPUT_ROOTS = ("work", "scratch")
ALLOWED_TEXT = ("version, sch erc, sch export <any>, pcb drc, pcb export <any>, pcb render, fp export svg, "
                "sym export svg")
EDIT_HINT = ("kai never lets kicad-cli change a project: `upgrade` rewrites its input in place and `jobset` "
             "writes wherever its file says. To change work/, use `kai edit <run> <label> --prepare`, edit the "
             "copy, `--check`, then `kai edit <run> <label> --apply --reason ...`")
_EXPANDS = re.compile(r"[$%]|^~")
_DECIMAL = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")  # a negative number is a value, not an option
_DEFINE = ("-D", "--define-var")
_DEFINE_PATHLIKE = re.compile(r"[/\\$%]|^~|\b[A-Za-z]:")
# KiCad's own side files: view state, caches, locks, autosaves, backups (not project content)
_SIDE_SUFFIX = (".kicad_prl", "fp-info-cache", ".lck")


class Refused(Exception):
    pass


def _spec(flags="", values="", inputs="", outputs="", *, positional=1, needs_output=True, short_help=True,
          refuse=None) -> dict:
    """Options of one kicad-cli subcommand by kind: flag, value, in (input path), out (output path)."""
    options = {}
    groups = (("flag", f"--help {'-h' if short_help else ''} {flags}"), ("value", values), ("in", inputs),
              ("out", f"-o --output {outputs}" if needs_output else outputs))
    for kind, names in groups:
        for name in names.split():
            options[name] = kind
    return {"options": options, "positional": positional, "needs_output": needs_output, "refuse": refuse or {}}


# Option lists from `kicad-cli <subcommand> --help` of kicad-cli 10.0.7.
_D = "-D --define-var"
_SEV = "--severity-all --severity-error --severity-warning --severity-exclusions --exit-code-violations"
_FAB = ("--sp --sketch-pads-on-fab-layers --hdnp --hide-DNP-footprints-on-fab-layers --sdnp "
        "--sketch-DNP-footprints-on-fab-layers --cdnp --crossout-DNP-footprints-on-fab-layers")
_SCH_PLOT_F = "-b --black-and-white -e --exclude-drawing-sheet --draw-hop-over"
_SCH_PLOT_V = f"{_D} --variant -t --theme --default-font --pages"
_3D_F = ("-f --force --no-unspecified --no-dnp --grid-origin --drill-origin --subst-models --board-only "
         "--cut-vias-in-body --no-board-body --no-components --include-tracks --include-pads --include-zones "
         "--include-inner-copper --include-silkscreen --include-soldermask --fuse-shapes --fill-all-vias "
         "--no-extra-pad-thickness")
_3D_V = f"{_D} --variant --component-filter --min-distance --net-filter --user-origin"
_LAYER_F = f"{_FAB} --subtract-soldermask --check-zones"
_LAYER_V = f"-l --layers --cl --common-layers {_D} --variant"
_REFVAL = "--erd --exclude-refdes --ev --exclude-value --ibt --include-border-title"
_SHEET = "--drawing-sheet"

LEAVES = {
    ("version",): _spec(values="--format", positional=0, needs_output=False),
    ("sch", "erc"): _spec(_SEV, f"{_D} --format --units"),
    ("pcb", "drc"): _spec(f"{_SEV} --all-track-errors --schematic-parity --refill-zones", f"{_D} --format --units",
                          refuse={"--save-board": "--save-board saves the input board in place"}),
    ("pcb", "render"): _spec("--use-board-stackup-colors --floor --perspective",
                             f"{_D} --variant -w --width --height --side --background --quality --preset --zoom "
                             "--pan --pivot --rotate --light-top --light-bottom --light-side --light-camera "
                             "--light-side-elevation", short_help=False),  # -h is both --help and --height here
    ("fp", "export", "svg"): _spec(f"{_FAB} --black-and-white", f"-l --layers {_D} -t --theme --fp --footprint"),
    ("sym", "export", "svg"): _spec("--black-and-white --include-hidden-pins --include-hidden-fields",
                                    "-t --theme -s --symbol"),
    ("sch", "export", "bom"): _spec("--exclude-dnp --include-excluded-from-bom --keep-tabs --keep-line-breaks",
                                    "--variant --preset --format-preset --fields --labels --group-by --sort-field "
                                    "--sort-asc --filter --field-delimiter --string-delimiter --ref-delimiter "
                                    "--ref-range-delimiter"),
    ("sch", "export", "dxf"): _spec(_SCH_PLOT_F, _SCH_PLOT_V, _SHEET),
    ("sch", "export", "hpgl"): _spec(_SCH_PLOT_F, f"{_SCH_PLOT_V} -p --pen-size -r --origin", _SHEET),
    ("sch", "export", "netlist"): _spec("", "--variant --format"),
    ("sch", "export", "pdf"): _spec(f"{_SCH_PLOT_F} --exclude-pdf-property-popups --exclude-pdf-hierarchical-links "
                                    "--exclude-pdf-metadata -n --no-background-color", _SCH_PLOT_V, _SHEET),
    ("sch", "export", "ps"): _spec(f"{_SCH_PLOT_F} -n --no-background-color", _SCH_PLOT_V, _SHEET),
    ("sch", "export", "python-bom"): _spec(),
    ("sch", "export", "svg"): _spec(f"{_SCH_PLOT_F} -n --no-background-color", _SCH_PLOT_V, _SHEET),
    **{("pcb", "export", k): _spec(_3D_F, _3D_V) for k in ("3dpdf", "brep", "glb", "ply", "stl", "u3d", "xao")},
    **{("pcb", "export", k): _spec(f"{_3D_F} --no-optimize-step", _3D_V) for k in ("step", "stpz")},
    ("pcb", "export", "vrml"): _spec("-f --force --no-unspecified --no-dnp --models-relative",
                                     f"{_D} --variant --user-origin --units", outputs="--models-dir"),
    ("pcb", "export", "drill"): _spec("--excellon-mirror-y --excellon-min-header --excellon-separate-th "
                                      "--generate-map --generate-report --generate-tenting",
                                      "--format --drill-origin --excellon-zeros-format --excellon-oval-format -u "
                                      "--excellon-units --map-format --gerber-precision", outputs="--report-path"),
    ("pcb", "export", "dxf"): _spec(f"{_LAYER_F} {_REFVAL} --uc --use-contours --udo --use-drill-origin "
                                    "--mode-single --mode-multi",
                                    f"{_LAYER_V} --ou --output-units --drill-shape-opt --scale", _SHEET),
    ("pcb", "export", "gencad"): _spec("-f --flip-bottom-pads --unique-pins --unique-footprints --use-drill-origin "
                                       "--store-origin-coord", _D),
    ("pcb", "export", "gerbers"): _spec(f"{_LAYER_F} {_REFVAL} --no-x2 --no-netlist --disable-aperture-macros "
                                        "--use-drill-file-origin --no-protel-ext --board-plot-params",
                                        f"{_LAYER_V} --precision", _SHEET),
    ("pcb", "export", "hpgl"): _spec(),
    ("pcb", "export", "ipc2581"): _spec("--compress", f"{_D} --precision --version --units --bom-col-int-id "
                                        "--bom-col-mfg-pn --bom-col-mfg --bom-col-dist-pn --bom-col-dist --bom-rev "
                                        "--variant", _SHEET),
    ("pcb", "export", "ipcd356"): _spec(),
    ("pcb", "export", "odb"): _spec("--check-zones", f"{_D} --precision --compression --units --variant", _SHEET),
    ("pcb", "export", "pdf"): _spec(f"{_LAYER_F} {_REFVAL} -m --mirror -n --negative --black-and-white "
                                    "--mode-single --mode-separate --mode-multipage --no-property-popups",
                                    f"{_LAYER_V} -t --theme --drill-shape-opt --scale --bg-color", _SHEET),
    ("pcb", "export", "pos"): _spec("--bottom-negate-x --use-drill-file-origin --smd-only --exclude-fp-th "
                                    "--exclude-dnp --gerber-board-edge", "--side --format --units --variant"),
    ("pcb", "export", "ps"): _spec(f"{_LAYER_F} {_REFVAL} -m --mirror -n --negative --black-and-white "
                                   "--mode-single --mode-multi -A --force-a4",
                                   f"{_LAYER_V} -t --theme --drill-shape-opt -C --track-width-correction "
                                   "-X --x-scale-factor -Y --y-scale-factor --scale", _SHEET),
    ("pcb", "export", "stats"): _spec("--exclude-footprints-without-pads --subtract-holes-from-board "
                                      "--subtract-holes-from-copper", "--format --units"),
    ("pcb", "export", "svg"): _spec(f"{_LAYER_F} -m --mirror -n --negative --black-and-white --fit-page-to-board "
                                    "--exclude-drawing-sheet --mode-single --mode-multi",
                                    f"{_LAYER_V} -t --theme --page-size-mode --drill-shape-opt --scale", _SHEET),
}


def _leaf(args: list[str]) -> tuple:
    for n in (3, 2, 1):
        if tuple(args[:n]) in LEAVES:
            return tuple(args[:n])
    shown = " ".join(args[:3]) or "(no subcommand)"
    raise Refused(f"`kicad-cli {shown}` is not allowed through kai cli (allowed: {ALLOWED_TEXT}). {EDIT_HINT}")


def _check_value(name: str, val: str) -> None:
    """kicad-cli's parser reads a value starting with '-' as the next option, whether it came as `--opt value`
    or `--opt=value` (`--units=--models-dir=C:/x` would smuggle an unchecked output)."""
    if not val or (val.startswith("-") and not _DECIMAL.fullmatch(val)):
        raise Refused(f"{name} needs a value: {val!r} is empty or starts with '-' and is not a number, so "
                      "kicad-cli would read it as another option")
    if name in _DEFINE:
        key, eq, value = val.partition("=")
        if not eq or not key.strip():
            raise Refused(f"{name} takes KEY=VALUE, got {val!r}")
        if key.strip().upper() == "KIPRJMOD":
            raise Refused(f"{name} {val!r}: KIPRJMOD is the project folder kai checks paths against; it cannot "
                          "be redefined")
        if _DEFINE_PATHLIKE.search(value):
            raise Refused(f"{name} {val!r}: path-like values ('/', '\\', a drive, '$', '%', a leading '~') are "
                          "refused: they would point kicad-cli at folders kai does not check")


def _abs(base: str, value: str, what: str) -> str:
    """The absolute form of a path argument; a trailing separator (directory hint) is kept."""
    if not value:
        raise Refused(f"{what} needs a path")
    if _EXPANDS.search(value):
        raise Refused(f"{what} {value!r}: '$', '%' and a leading '~' are refused in paths (kicad-cli expands "
                      "variables in them, so the checked path would not be the one written)")
    if any(WIN_DEVICE_RE.fullmatch(part.rstrip(" .")) for part in re.split(r"[\\/]", value)):
        raise Refused(f"{what} {value!r} names a reserved device (CON, NUL, COM1, ...); use a plain file name")
    p = os.path.abspath(os.path.join(base, value))
    if ":" in os.path.splitdrive(p)[1]:
        raise Refused(f"{what} {value!r} names an NTFS alternate data stream (':' after the drive); use a plain "
                      "file name")
    return p + os.sep if value.endswith(("/", "\\")) and not p.endswith(os.sep) else p


def _parts(run: Run, p: str) -> tuple:
    try:
        return Path(os.path.relpath(p, run.path)).parts
    except ValueError:  # another drive
        return ()


def _check_input(run: Run, path: str, what: str) -> None:
    parts = _parts(run, path)
    if not (len(parts) >= 2 and os.path.normcase(parts[0]) in INPUT_ROOTS and inside_unlinked(path, run.path)):
        raise Refused(f"{what} {path}: inputs must lie below {run.path / 'work'} or {run.path / 'scratch'} (not "
                      "original/, exports/, reports/ or outside the run) with no link or junction on the way")
    if os.path.isfile(path) and os.stat(path).st_nlink > 1:
        raise Refused(f"{what} {path} is a hard link shared with another file; copy it to a new file first")


def _check_side_files(path: str) -> None:
    """kicad-cli writes <stem>.kicad_prl beside a board it loads (observed with 10.0.7; KiCad's lock file
    ~<name>.lck too): neither may lead the write elsewhere."""
    folder, name = os.path.split(path.rstrip("\\/"))
    for side in (f"{os.path.splitext(name)[0]}.kicad_prl", f"~{name}.lck"):
        s = os.path.join(folder, side)
        if os.path.lexists(s) and (is_link(s) or not os.path.isfile(s) or os.stat(s).st_nlink > 1):
            raise Refused(f"{s}: kicad-cli writes this file beside its input {name}, and it is a link, junction, "
                          "folder or hard link; remove it first")


def _check_new(path: str, what: str) -> None:
    """kicad-cli overwrites in place (through hard links) and writes files and folders inside output folders
    (through links found there): an output must be a new path or an empty folder."""
    q = path.rstrip("\\/")
    if not os.path.lexists(q):
        return
    if os.path.isdir(q) and not is_link(q):
        if os.listdir(q):
            raise Refused(f"{what} {q} is a folder that is not empty: kicad-cli writes into it and would overwrite "
                          "or follow what is there; outputs must be new (a new path or an empty folder)")
        return
    raise Refused(f"{what} {q} exists: kicad-cli overwrites in place (through a hard link too); outputs must be "
                  "new")


def _check_owned(export_dir: Path) -> None:
    """kai export's own folder: steps write beside each other, so it may hold files, but only plain files
    made by this export (no link, junction or hard link) and no manifest yet."""
    if (export_dir / "manifest.json").exists():
        raise Refused(f"{export_dir} is a finished export (it has a manifest.json); exports are never overwritten")
    skipped = []
    shared = [str(f) for f in _walk(export_dir, skipped) if f.stat().st_nlink > 1]
    if skipped or shared:
        raise Refused(f"{export_dir} holds links or hard links ({', '.join(map(str, skipped + shared))[:300]})")


def _check_output(run: Run, path: str, what: str, export_dir: Path | None, *,
                  raw_val: str | None = None, base: str | None = None) -> None:
    parts = _parts(run, path)
    if export_dir is None:
        if not (len(parts) >= 2 and os.path.normcase(parts[0]) == OUTPUT_ROOT and inside_unlinked(path, run.path)):
            detail = ""
            if raw_val is not None and base is not None:
                norm_raw = raw_val.replace("\\", "/")
                while norm_raw.startswith("./"):
                    norm_raw = norm_raw[2:]
                head = norm_raw.split("/", 1)[0].lower() if norm_raw else ""
                if not os.path.isabs(raw_val) and head == OUTPUT_ROOT:
                    suggested = run.path / Path(norm_raw)
                else:
                    leaf = Path(raw_val.rstrip("\\/")).name or "output"
                    suggested = run.path / OUTPUT_ROOT / leaf
                try:
                    rel_hint = os.path.relpath(str(suggested), base).replace("\\", "/")
                except ValueError:
                    rel_hint = None
                if rel_hint:
                    example = f"relative to cwd (e.g. '{rel_hint}') or an absolute path (e.g. {suggested})"
                else:
                    example = f"an absolute path under scratch/ (e.g. {suggested})"
                detail = (f" (argument {raw_val!r} resolved from cwd {base} -> {path}; "
                          f"use {example})")
            raise Refused(f"{what} {path}: kai cli writes only below {run.path / OUTPUT_ROOT} (exports/ is written "
                          "by `kai export`; never work/, original/, reports/ or outside the run), with no link or "
                          f"junction on the way{detail}")
        _check_new(path, what)
        return
    own = os.path.normcase(path.rstrip("\\/")) == os.path.normcase(str(export_dir))
    if not ((own or inside_unlinked(path, export_dir)) and _parts(run, str(export_dir))[:1] == ("exports",)
            and inside_unlinked(export_dir, run.path)):
        raise Refused(f"{what} {path} is not inside this export's folder {export_dir}")


def plan(run: Run, args: list[str], export_dir: Path | None = None) -> dict:
    """Check a kicad-cli argument list against the allowed subcommands and path rules (raises Refused).

    `export_dir` (kai export only) is the one folder below exports/ the outputs go to instead of scratch/."""
    if not args:
        raise Refused("no kicad-cli arguments: kai cli <run> [--] <subcommand> [options] <input>")
    key = _leaf(args)
    spec = LEAVES[key]
    cwd = str(run.tree("work") if run.kind == "library" else run.project_files("work")["dir"])
    items, positionals, rest, i = [], [], list(args[len(key):]), 0
    while i < len(rest):
        tok = rest[i]
        i += 1
        if not tok.startswith("-") or tok == "-":
            positionals.append(tok)
            continue
        name, eq, val = tok.partition("=")
        if name in spec["refuse"]:
            raise Refused(f"{spec['refuse'][name]}. {EDIT_HINT}")
        kind = spec["options"].get(name)
        if kind is None:
            raise Refused(f"unknown option {name!r} for `kicad-cli {' '.join(key)}` (kai cli checks options against "
                          "kicad-cli 10.0.7's help; see `kai cli <run> -- " + " ".join(key) + " --help`)")
        if kind == "flag":
            if eq:
                raise Refused(f"{name} takes no value")
            items.append((kind, name, None))
            continue
        if not eq:
            if i >= len(rest):
                raise Refused(f"{name} needs a value")
            val = rest[i]
            i += 1
        _check_value(name, val)
        items.append((kind, name, val))
    help_ = any(k == "flag" and n in ("-h", "--help") for k, n, _ in items)
    if len(positionals) != spec["positional"] and not (help_ and len(positionals) < spec["positional"]):
        raise Refused(f"`kicad-cli {' '.join(key)}` takes {spec['positional']} input file(s), got {positionals}")
    outs = [v for k, n, v in items if k == "out" and n in ("-o", "--output")]
    if spec["needs_output"] and not outs and not help_:
        raise Refused(f"`kicad-cli {' '.join(key)}` needs -o/--output: without it kicad-cli writes next to its "
                      "input or into the cwd (work/). Give a new path below <run>/scratch/")
    names = {n for _k, n, _v in items}
    if "--generate-report" in names and "--report-path" not in names:
        raise Refused("--generate-report needs --report-path: without it kicad-cli writes the report beside the "
                      "-o folder, outside the checked path")
    if export_dir is not None:
        _check_owned(export_dir)
    out_base = os.path.dirname(_abs(cwd, outs[-1], "-o").rstrip("\\/")) if outs else cwd
    cmd, inputs, outputs = list(key), [], []
    for kind, name, val in items:
        if kind == "flag":
            cmd.append(name)
        elif kind == "value":
            cmd += [name, val]
        elif kind == "in":
            p = _abs(cwd, val, name)
            _check_input(run, p, name)
            inputs.append(p)
            cmd += [name, p]
        else:  # VRML --models-dir is relative to the output file's folder; everything else to the cwd
            base = out_base if name == "--models-dir" else cwd
            p = _abs(base, val, name)
            _check_output(run, p, name, export_dir, raw_val=val, base=base)
            outputs.append(p)
            cmd += [name, p]
    for val in positionals:
        p = _abs(cwd, val, "input")
        _check_input(run, p, "input")
        _check_side_files(p)
        inputs.append(p)
        cmd.append(p)
    return {"subcommand": " ".join(key), "cmd": [str(KICAD_CLI), *cmd], "cwd": cwd, "inputs": inputs,
            "outputs": outputs}


def _side_file(name: str) -> bool:
    return name.endswith(_SIDE_SUFFIX) or name.startswith(("_autosave-", "~"))


def _tree_state(run: Run) -> dict:
    """(size, mtime) of the files in work/ (KiCad's side files excluded) and of every file in original/."""
    state = {}
    for tree in ("work", "original"):
        root = run.tree(tree)
        walk = (_walk(root, None, lambda d: not d.endswith("-backups"), lambda n: not _side_file(n))
                if tree == "work" else _walk(root))
        for f in walk:
            st = f.stat()
            state[f"{tree}/{f.relative_to(root).as_posix()}"] = (st.st_size, st.st_mtime_ns)
    return state


def _output_state(outputs: list[str]) -> dict:
    """(size, mtime) of the files at each output path (a file, or a folder's tree) and beside it."""
    state = {}
    for out in outputs:
        p = Path(out.rstrip("\\/"))
        files = list(_walk(p)) if p.is_dir() else [p] if p.is_file() else []
        if p.parent.is_dir():  # kicad-cli writes some files beside the output (e.g. the drill report)
            files += [c for c in p.parent.iterdir() if c.is_file()]
        for f in files:
            st = f.stat()
            state[str(f)] = (st.st_size, st.st_mtime_ns)
    return state


def _changed(before: dict, after: dict) -> list[str]:
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def execute(run: Run, args: list[str], timeout: float | None = None, export_dir: Path | None = None) -> dict:
    """Plan, run kicad-cli through core.run_cmd and journal the call; the record has stdout and stderr too."""
    p = plan(run, args, export_dir)
    trees, outs = _tree_state(run), _output_state(p["outputs"])
    rc, out, err, elapsed = run_cmd(p["cmd"], cwd=Path(p["cwd"]), timeout=1800 if timeout is None else timeout)
    written = [Path(f) for f in _changed(outs, _output_state(p["outputs"]))]
    rec = {"subcommand": p["subcommand"], "args": list(args), "command": p["cmd"], "cwd": p["cwd"],
           "inputs": p["inputs"], "outputs": p["outputs"],
           "written": [f.relative_to(run.path).as_posix() for f in written if f.exists()],
           "rc": rc, "elapsed": round(elapsed, 1)}
    if changed := _changed(trees, _tree_state(run)):
        rec["project_files_changed"] = changed
        print(f"kai: warning: kicad-cli changed project files: {', '.join(changed[:10])}", file=sys.stderr)
    run.journal("cli", **rec)
    return rec | {"stdout": out, "stderr": err}


def cmd_cli(a) -> int:
    run = Run.resolve(a.run)
    args = a.args[1:] if a.args[:1] == ["--"] else a.args  # `--` is optional (PowerShell drops it in-process)
    try:
        rec = execute(run, args, timeout=a.timeout)
    except Refused as exc:
        die(f"refused (nothing was run): {exc}")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.write(rec["stdout"])
    sys.stderr.write(rec["stderr"])
    return rec["rc"]
