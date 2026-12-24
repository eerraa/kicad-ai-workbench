"""Library runs: KiCad symbol/footprint libraries as a run target, `kai libcheck` and the library verdict.

A library run copies a folder of KiCad libraries, a single .kicad_sym or a single .pretty into original/
(read-only) and work/ exactly like a project run (same run folder, lock, source manifest and close). 3D model
files (.step/.wrl/...) are not copied unless asked (--with-3d): they are most of a library's size and are
rarely edited; model references then resolve against the source, which kai only reads.

libcheck reports, for the work libraries:
  load        every library loads in the installed KiCad (kicad-cli sym/fp export svg on a scratch copy);
              a failing library is narrowed down to the symbols/footprints that fail on their own
  references  symbol Footprint fields and footprint 3D model paths that resolve to nothing, each marked
              new or pre-existing (also unresolved in original/)
  changes     symbols (per symbol), footprints (per file) and other files added/removed/changed vs original/
  formats     source file formats older/newer than what the installed KiCad writes (same warning as projects)
"""
from __future__ import annotations

import collections
import hashlib
import itertools
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from . import project
from .core import (
    COPY_EXCLUDE_DIRS, KICAD_BIN, KICAD_CLI, KICAD_SETTINGS_VERSION, USER_KICAD_CONFIG, die, inside, inside_unlinked,
    is_link, now, path_hazard, print_json, read_json, remove_tree, run_cmd, sha256_file, write_json, write_text,
)
from .profiles import check_profile, match_profile, run_profile
from .run import Run, _iter_tree, _walk, read_journal

MODEL_SUFFIXES = (".step", ".stp", ".stpz", ".wrl", ".wrz", ".iges", ".igs")
TABLES = ("sym-lib-table", "fp-lib-table")
USER_CONFIG = USER_KICAD_CONFIG  # the user's global lib tables and kicad_common.json: only read
KICAD_SHARE = KICAD_BIN.parent / "share" / "kicad"
BISECT_BUDGET = 40  # kicad-cli runs per failing library spent on finding the failing items
LIB_SAVES = "the symbol/footprint editor, or kicad-cli sym/fp upgrade"
LIBRARY_FLOW = ("library flow: kai libcheck <run> -> edit the libraries in work/ -> kai libcheck <run> -> "
                "kai final <run> -> kai close <run> --status ...")


# --------------------------------------------------------------------------
# S-expressions (KiCad library and lib-table files)
# --------------------------------------------------------------------------

_TOKEN = re.compile(r'\s+|\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+', re.S)


class SexprError(ValueError):
    pass


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _unescape(s: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), s) if "\\" in s else s


def parse_sexpr(text: str) -> tuple[list, list[tuple[int, int]]]:
    """The file's form as nested lists (strings unquoted) and the (start, end) offsets of its list children.

    Anything after the form is ignored. Errors name the line, as a hint for a library KiCad cannot load."""
    stack: list = []
    spans: list = []
    pos = 0
    for m in _TOKEN.finditer(text):
        if m.start() != pos:
            break
        pos = m.end()
        tok = m.group()
        c = tok[0]
        if c == "(":
            stack.append(([], m.start()))
        elif c == ")":
            if not stack:
                raise SexprError(f"line {_line(text, m.start())}: unmatched ')'")
            node, start = stack.pop()
            if not stack:
                return node, spans
            stack[-1][0].append(node)
            if len(stack) == 1:
                spans.append((start, pos))
        elif not c.isspace():
            if not stack:
                raise SexprError(f"line {_line(text, m.start())}: text outside a form: {tok[:40]!r}")
            stack[-1][0].append(_unescape(tok[1:-1]) if c == '"' else tok)
    if pos != len(text):
        raise SexprError(f"line {_line(text, pos)}: unterminated string")
    if stack:
        raise SexprError(f"line {_line(text, stack[-1][1])}: '(' opened here is never closed "
                         f"({len(stack)} open at the end of the file)")
    raise SexprError("empty file: no form")


def _read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def _children(form: list, head: str) -> list:
    return [c for c in form if isinstance(c, list) and c and c[0] == head]


def _int(value) -> int | None:
    return int(value) if isinstance(value, str) and value.isdigit() else None


def read_symbol_lib(path: Path) -> dict:
    """{version, symbols: {name: form}, blocks: [(name, (start, end))] (duplicates kept), text} or {error}."""
    text = _read_text(path)
    try:
        root, spans = parse_sexpr(text)
    except SexprError as exc:
        return {"error": str(exc), "version": header_version(path)}
    if not root or root[0] != "kicad_symbol_lib":
        return {"error": f"not a symbol library: root form {str(root[0] if root else '')[:40]!r}",
                "version": header_version(path)}
    version, symbols, blocks = None, {}, []
    for child, span in zip([c for c in root if isinstance(c, list)], spans):
        if child and child[0] == "version" and len(child) > 1:
            version = _int(child[1])
        elif child and child[0] == "symbol" and len(child) > 1 and isinstance(child[1], str):
            symbols[child[1]] = child
            blocks.append((child[1], span))
    counts = collections.Counter(n for n, _ in blocks)
    return {"version": version, "symbols": symbols, "blocks": blocks, "text": text,
            "duplicates": sorted(n for n, c in counts.items() if c > 1)}


def symbol_properties(form: list) -> dict:
    return {c[1]: c[2] for c in _children(form, "property") if len(c) > 2 and isinstance(c[1], str)
            and isinstance(c[2], str)}


def footprint_models(form: list) -> list[tuple[str, bool]]:
    """[(path, visible)] of a footprint form's 3D models."""
    return [(m[1], not any(c in ("hide", ["hide"], ["hide", "yes"]) for c in m[2:]))
            for m in _children(form, "model") if len(m) > 1 and isinstance(m[1], str)]


def embedded_names(form: list) -> set[str]:
    """Names of the files embedded in a footprint or board form."""
    return {n[1] for e in _children(form, "embedded_files") for f in _children(e, "file")
            for n in _children(f, "name") if len(n) > 1 and isinstance(n[1], str)}


def read_footprint(path: Path) -> dict:
    """{name, version, models: [path], embedded: {names}} or {error, version}."""
    try:
        root, _ = parse_sexpr(_read_text(path))
    except SexprError as exc:
        return {"error": str(exc), "version": header_version(path)}
    if not root or root[0] not in ("footprint", "module"):
        return {"error": f"not a footprint: root form {str(root[0] if root else '')[:40]!r}",
                "version": header_version(path)}
    version = next((_int(c[1]) for c in _children(root, "version") if len(c) > 1), None)
    name = root[1] if len(root) > 1 and isinstance(root[1], str) else None
    return {"name": name, "version": version, "models": [path for path, _ in footprint_models(root)],
            "embedded": embedded_names(root)}


_HEADER = re.compile(rb'\A\s*\((?:kicad_symbol_lib|footprint\s+(?:"(?:[^"\\]|\\.)*"|[^\s()"]+)'
                     rb'|module\s+(?:"(?:[^"\\]|\\.)*"|[^\s()"]+))\s*\(version\s+(\d+)\s*\)')


def header_version(path: Path) -> int | None:
    """The `(version N)` right after a symbol library's or footprint's opening, else None."""
    with open(path, "rb") as fh:
        m = _HEADER.match(fh.read(4096))
    return int(m.group(1)) if m else None


# --------------------------------------------------------------------------
# targets, inventory, formats and init
# --------------------------------------------------------------------------

def _scan(folder: Path) -> tuple[bool, list[str]]:
    """(the folder holds a library at any depth, the .kicad_pro files at any depth); links not followed."""
    has, pros = False, []
    for cur, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in COPY_EXCLUDE_DIRS and not is_link(Path(cur) / d)]
        has = has or any(f.lower().endswith(".kicad_sym") for f in files) \
            or any(d.lower().endswith(".pretty") for d in dirs)
        pros += [str(Path(cur) / f) for f in files if f.lower().endswith(".kicad_pro")]
    return has, pros


def _refuse_projects(p: Path, pros: list[str]) -> None:
    if pros:
        die(f"library target {p} also holds KiCad project(s) ({', '.join(pros[:3])}): a library run copies no "
            "project. Start the project by its .kicad_pro, or a library folder that holds no project.")


def library_target(ref: str) -> Path | None:
    """The library a start/init target names: a .kicad_sym file, a .pretty folder, or a folder holding
    libraries (at any depth) but no .kicad_pro of its own. None means a project target. A .kicad_sym/.pretty
    path that no longer exists still counts, so its run can be resumed (e.g. to close it).

    Refused first, for both kinds (project.check_target): a link or junction, a folder holding the workbench,
    data root, runs/ or archive/, and anything inside them but archive/. A library target holding a .kicad_pro
    at any depth is refused too."""
    project.check_target(Path(ref), "target")
    p = Path(ref).resolve()
    suffix = p.suffix.lower()
    if suffix == ".kicad_sym" and not p.is_dir():
        return p
    if suffix == ".pretty" and not p.is_file():
        if p.is_dir():
            _refuse_projects(p, _scan(p)[1])
        return p
    if p.is_dir() and not any(p.glob("*.kicad_pro")):
        has, pros = _scan(p)
        if has:
            _refuse_projects(p, pros)
            return p
    return None


def libraries(tree: Path, rels: list[str]) -> dict:
    """Library files under tree/<rel> (kai copy exclusions applied, links not followed), keyed by the path
    relative to tree: sym {file: path}, fp {.pretty dir: {footprint: path}}, tables {file: path}, other."""
    out: dict = {"sym": {}, "fp": {}, "tables": {}, "other": {}}
    for rel in rels:
        for p in _iter_tree(tree / rel):
            r, low = p.relative_to(tree).as_posix(), p.name.lower()
            if low.endswith(".kicad_mod") and p.parent.name.lower().endswith(".pretty"):
                out["fp"].setdefault(p.parent.relative_to(tree).as_posix(), {})[p.stem] = p
            elif low.endswith(".kicad_sym"):
                out["sym"][r] = p
            elif p.name in TABLES:
                out["tables"][r] = p
            else:
                out["other"][r] = p
    return out


def inventory(libs: dict) -> dict:
    syms = []
    for rel, p in sorted(libs["sym"].items()):
        info = read_symbol_lib(p)
        rec = {"file": rel, "symbols": len(info.get("symbols", {})), "version": info.get("version")}
        if "error" in info:
            rec["parse_error"] = info["error"]
        if info.get("duplicates"):
            rec["duplicate_symbols"] = info["duplicates"]  # KiCad keeps only one of each
        syms.append(rec)
    fps = []
    for rel, files in sorted(libs["fp"].items()):
        versions = [header_version(p) for p in files.values()]
        fps.append({"library": rel, "footprints": len(files),
                    "versions": sorted({v for v in versions if v is not None}),
                    "without_version": sum(v is None for v in versions)})
    return {"symbol_libraries": syms, "footprint_libraries": fps, "lib_tables": sorted(libs["tables"]),
            "other_files": len(libs["other"]),
            "totals": {"symbol_libraries": len(syms), "symbols": sum(s["symbols"] for s in syms),
                       "footprint_libraries": len(fps), "footprints": sum(f["footprints"] for f in fps)}}


_PROBES = {
    "sym": ("probe.kicad_sym", '(kicad_symbol_lib (version 20211014) (generator "kai_format_probe"))\n'),
    "fp": ("probe.pretty/probe.kicad_mod",
           '(footprint "probe" (version 20211014) (generator "kai_format_probe") (layer "F.Cu") (attr smd))\n'),
}


def installed_formats(run_dir: Path) -> dict:
    """The formats the installed KiCad writes, found exactly: a minimal old-format symbol library and footprint
    in scratch/format-check/ are upgraded by `kicad-cli sym|fp upgrade --force` and read back."""
    out: dict = {}
    for kind, (rel, text) in _PROBES.items():
        f = run_dir / "scratch" / "format-check" / kind / rel
        write_text(f, text)
        target = f.parent if kind == "fp" else f
        rc, so, se, _ = run_cmd([KICAD_CLI, kind, "upgrade", "--force", target], cwd=f.parent, timeout=300)
        out[kind] = header_version(f) if rc == 0 else None
        if out[kind] is None:
            out[f"{kind}_error"] = f"kicad-cli {kind} upgrade exited {rc}: {(se or so).strip()[:300]}"
    return out


def _status(n: int | None, m: int | None) -> str:
    return "unknown" if n is None or m is None else "older" if n < m else "newer" if n > m else "same"


def library_formats(libs: dict, installed: dict, kicad: str | None) -> dict:
    """Per library: the source format(s) versus what the installed KiCad writes."""
    recs = []
    for rel, p in sorted(libs["sym"].items()):
        n, m = header_version(p), installed.get("sym")
        rec = {"file": rel, "kind": "sym", "source": n, "installed": m, "status": _status(n, m)}
        if m is None:
            rec["error"] = installed.get("sym_error")
        recs.append(rec)
    for rel, files in sorted(libs["fp"].items()):
        versions = [header_version(p) for p in files.values()]
        known = [v for v in versions if v is not None]
        m = installed.get("fp")
        oldest, newest = (min(known), max(known)) if known else (None, None)
        n = newest if m is not None and newest is not None and newest > m else oldest
        rec = {"file": rel, "kind": "fp", "source": n, "oldest": oldest, "newest": newest, "installed": m,
               "status": _status(n, m), "without_version": len(versions) - len(known)}
        if m is None:
            rec["error"] = installed.get("fp_error")
        recs.append(rec)
    return {"kicad": kicad, "installed": installed, "libraries": recs}


def library_warnings(formats: dict) -> list[str]:
    """The project format warnings (project.format_warning), per library."""
    kicad = project.kicad_label(formats)
    out = []
    for rec in formats.get("libraries", []):
        what = "symbol library" if rec["kind"] == "sym" else "footprint library"
        w = project.format_warning(f"{what} {rec['file']}", rec, kicad, LIB_SAVES)
        if w:
            out.append(w)
        if rec.get("without_version"):
            out.append(f"{rec['without_version']} footprint(s) in {rec['file']} have no (version N) header: their "
                       f"file format could not be compared with what {kicad} writes")
    return out


def _source_models(target: Path) -> dict:
    files = [p for p in _walk(target) if p.name.lower().endswith(MODEL_SUFFIXES)]
    return {"files": len(files), "bytes": sum(p.stat().st_size for p in files)}


def init_library_run(target: Path, run_name: str | None = None, profile: str | None = None,
                     with_3d: bool = False) -> tuple[Run, dict]:
    suffix = target.suffix.lower()
    if not target.exists() or (suffix == ".kicad_sym" and not target.is_file()) \
            or (suffix == ".pretty" and not target.is_dir()):
        die(f"library not found: {target}")
    if target.parent == target or not target.name:
        die(f"a drive root cannot be a library target: {target}")
    project.check_target(target, "library")
    root, rel = target.parent, target.name
    found = libraries(root, [rel])
    if not found["sym"] and not found["fp"]:
        die(f"no KiCad library to copy in {target}: no *.kicad_sym file and no .kicad_mod in a *.pretty folder "
            "(links and junctions are not followed)")
    profile = profile or match_profile(target.stem)
    check_profile(profile)  # an unknown profile or a broken settings style is refused before the run folder exists
    run_dir, run_name = project.new_run_dir(run_name or target.stem)
    manifest, skipped_links = project.copy_sources(run_dir, root, [rel], () if with_3d else MODEL_SUFFIXES)
    tools = project.tool_versions()
    libs = libraries(run_dir / "original", [rel])
    formats = library_formats(libs, installed_formats(run_dir), tools.get("kicad_cli"))
    inv = inventory(libs)
    inv["models"] = {**_source_models(target), "copied": with_3d}
    warnings = library_warnings(formats)
    project.warn(warnings)
    notes = []
    if inv["models"]["files"] and not with_3d:
        notes.append(f"{inv['models']['files']} 3D model file(s) ({inv['models']['bytes'] / 1e6:.1f} MB) were not "
                     "copied: model references resolve against the source, which kai only reads (start a new "
                     "run with --with-3d to edit models)")
    meta = {
        "kind": "library", "name": run_name, "created": now(),
        "source_library": str(target), "source_root": str(root), "library_name": target.stem,
        "copied_dirs": [rel], "models_copied": with_3d, "skipped_links": skipped_links,
        "source_git": project.source_git_state(target if target.is_dir() else root),
        "tools": tools, "file_formats": formats, "inventory": inv,
    }
    run = project.finish_run(run_dir, meta, manifest, root, profile, target)
    note_warnings = project.profile_notes_warnings(run_dir)
    project.warn(note_warnings)
    warnings = warnings + note_warnings
    return run, {"run": str(run_dir), "kind": "library", "files_copied": len(manifest), "copied_dirs": [rel],
                 "inventory": inv, "skipped_links": skipped_links, "source_git": meta["source_git"],
                 "profile": meta["profile"]["_chain"],
                 "design_policy": meta["profile"].get("design_policy"), "tools": tools, "file_formats": formats,
                 "warnings": warnings, "notes": notes}


# --------------------------------------------------------------------------
# load check
# --------------------------------------------------------------------------

class _Loader:
    """Loads libraries with `kicad-cli <sym|fp> export svg` in scratch/libcheck/ copies (never in work/)."""

    def __init__(self, run: Run):
        # Every delete is rooted at the run folder: a link or junction at scratch/ or libcheck/ is refused, never
        # followed (rooted at scratch/, a junctioned scratch/ would itself have been the trusted root).
        self.root = run.path
        self.base = run.path / "scratch" / "libcheck"
        if not inside_unlinked(self.base, self.root):
            die(f"{self.base} leads through a link or junction: libcheck does not use it; remove it by hand")
        if os.path.lexists(self.base):
            remove_tree(self.base, self.root)
        self.base.mkdir(parents=True)
        self.count = itertools.count(1)
        self.runs = 0

    def load(self, kind: str, name: str, fill) -> tuple[bool, str]:
        d = self.base / str(next(self.count))
        lib = d / name
        (lib if kind == "fp" else d).mkdir(parents=True)
        fill(lib)
        (d / "svg").mkdir()
        rc, so, se, _ = run_cmd([KICAD_CLI, kind, "export", "svg", "-o", d / "svg", lib], cwd=d, timeout=600)
        self.runs += 1
        remove_tree(d, self.root)
        return rc == 0, f"kicad-cli {kind} export svg exited {rc}: {(se or so).strip()[-300:]}"

    def close(self) -> None:
        remove_tree(self.base, self.root)


def _copy_files(files: list[Path]):
    def fill(lib: Path) -> None:
        for f in files:
            shutil.copyfile(f, lib / f.name)  # not copy2: original/ files are read-only
    return fill


def _bisect(items: list, loads) -> tuple[list, str | None]:
    """Items that fail to load on their own (the whole list is known to fail), by halving within the budget."""
    bad, todo, budget, note = [], [items], BISECT_BUDGET, None
    while todo:
        group = todo.pop()
        if len(group) == 1:
            bad.append(group[0])
            continue
        mid = len(group) // 2
        failing = []
        for half in (group[:mid], group[mid:]):
            if budget <= 0:
                return bad, f"search stopped after {BISECT_BUDGET} kicad-cli runs; more items may fail"
            budget -= 1
            if not loads(half):
                failing.append(half)
        if not failing:
            note = "some items fail only together (each half loads on its own)"
        todo += failing
    return bad, note


def _narrow(items: list, loads) -> tuple[list, str | None, str | None]:
    """(_bisect's failing items, its note, why the failure is library-wide instead): when the search ran out
    of budget without any tested subset loading, no item is named."""
    results: list = []

    def track(subset) -> bool:
        results.append(loads(subset))
        return results[-1]

    bad, note = _bisect(items, track)
    if note and note.startswith("search stopped") and not any(results) and len(items) > 1:
        return [], note, (f"no tested subset of its {len(items)} items loads: the failure looks library-wide, not "
                          "caused by single items")
    return bad, note, None


def _parents(symbols: dict) -> dict:
    """{derived symbol: the symbol it extends}."""
    out = {}
    for name, form in symbols.items():
        ext = _children(form, "extends")
        if ext and len(ext[0]) > 1 and isinstance(ext[0][1], str):
            out[name] = ext[0][1]
    return out


def _ancestors(name: str, parents: dict, symbols: dict) -> list[str]:
    chain, p = [], parents.get(name)
    while p is not None and p in symbols and p not in chain and p != name:
        chain.append(p)
        p = parents.get(p)
    return chain


def _load_symbol_lib(loader: _Loader, path: Path) -> tuple[bool, dict]:
    ok, msg = loader.load("sym", path.name, lambda lib: shutil.copyfile(path, lib))
    if ok:
        return True, {}
    rec: dict = {"error": msg}
    info = read_symbol_lib(path)
    if "error" in info:
        rec["parse_hint"] = info["error"]
        return False, rec
    blocks, text, symbols = info["blocks"], info["text"], info["symbols"]
    if not blocks:
        rec["library_wide"] = "the library holds no symbol: the failure is in the file itself"
        return False, rec
    head = text[:blocks[0][1][0]]
    parents = _parents(symbols)

    def loads(subset) -> bool:
        # A derived symbol is loaded with its parent chain: KiCad refuses a derived symbol without its parent.
        want = {n for n, _ in subset}
        for n in list(want):
            want.update(_ancestors(n, parents, symbols))
        body = head + "\n".join(text[s:e] for n, (s, e) in blocks if n in want) + "\n)\n"
        return loader.load("sym", path.name, lambda lib: write_text(lib, body))[0]

    if not loads([]):
        rec["library_wide"] = ("the library does not load even with every symbol removed: the failure is in the file "
                               "itself (header or library-level forms), not in a symbol")
        return False, rec
    bad, note, wide = _narrow(blocks, loads)
    if wide:
        rec["library_wide"] = wide
    else:
        names = {n for n, _ in bad}
        # a symbol fails with its failing parent: name the parent only
        rec["failing_symbols"] = sorted(n for n in names if not set(_ancestors(n, parents, symbols)) & names)
        if len(rec["failing_symbols"]) < len(names):
            rec["derived_note"] = "symbols derived from a failing symbol are not listed separately"
    if note:
        rec["search_note"] = note
    return False, rec


def _load_footprint_lib(loader: _Loader, name: str, files: dict) -> tuple[bool, dict]:
    paths = [files[k] for k in sorted(files)]
    ok, msg = loader.load("fp", name, _copy_files(paths))
    if ok:
        return True, {}
    bad, note, wide = _narrow(paths, lambda subset: loader.load("fp", name, _copy_files(subset))[0])
    rec: dict = {"error": msg}
    if wide:
        rec["library_wide"] = wide
    else:
        rec["failing_footprints"] = sorted(p.stem for p in bad)
        hints = {p.stem: read_footprint(p).get("error") for p in bad}
        if any(hints.values()):
            rec["parse_hints"] = {k: v for k, v in hints.items() if v}
    if note:
        rec["search_note"] = note
    return False, rec


def load_check(run: Run, work: dict, original: dict) -> dict:
    if not KICAD_CLI.exists():
        return {"ran": False, "error": f"kicad-cli not found: {KICAD_CLI}", "libraries": [], "failed": []}
    loader = _Loader(run)
    out = []
    try:
        for rel, p in sorted(work["sym"].items()):
            ok, rec = _load_symbol_lib(loader, p)
            if not ok and rel in original["sym"]:
                rec["pre_existing"] = not loader.load("sym", p.name,
                                                      lambda lib: shutil.copyfile(original["sym"][rel], lib))[0]
            out.append({"library": rel, "kind": "sym", "loads": ok, **rec})
        for rel, files in sorted(work["fp"].items()):
            name = Path(rel).name
            ok, rec = _load_footprint_lib(loader, name, files)
            if not ok and rel in original["fp"]:
                orig = [original["fp"][rel][k] for k in sorted(original["fp"][rel])]
                rec["pre_existing"] = not loader.load("fp", name, _copy_files(orig))[0]
            out.append({"library": rel, "kind": "fp", "loads": ok, **rec})
    finally:
        loader.close()
    return {"ran": True, "tool": "kicad-cli sym/fp export svg on a scratch copy of each library",
            "kicad_cli_runs": loader.runs, "libraries": out, "failed": [r for r in out if not r["loads"]]}


# --------------------------------------------------------------------------
# references: symbol Footprint fields and footprint 3D models
# --------------------------------------------------------------------------

_VAR = re.compile(r"\$\{([^}]*)\}|\$\(([^)]*)\)")


MAJOR = KICAD_SETTINGS_VERSION.split(".")[0]
# Variables kai expands: KiCad's own (KICAD*, KISYS3DMOD, KIPRJMOD) and those defined in kicad_common.json. Any
# other ${NAME} would be a process environment value (a user name, a token, a home folder) that has no place in
# libcheck.json, final.json or the archive: it is not expanded and its value is never reported.
_KICAD_NAME = re.compile(r"KICAD\w*|KISYS3DMOD")
# KiCad 10 resolves an undefined versioned name (any KICADn, n other than the installed one, or no n) of these
# through the installed version's variable, and KISYS3DMOD through its 3DMODEL_DIR (kicad-cli 10 pcb export
# step resolves ${KICAD6/9/77_3DMODEL_DIR}, ${KICAD9_FOOTPRINT_DIR}, ${KICAD9_SYMBOL_DIR}, ${KICAD9_3RD_PARTY}
# and ${KISYS3DMOD}; ${KICAD9_TEMPLATE_DIR} stays unresolved).
_FALLBACK = re.compile(r"KICAD\d*_(3DMODEL_DIR|FOOTPRINT_DIR|SYMBOL_DIR|3RD_PARTY)")
_PLAIN_NAME = re.compile(r"[^/\\:\x00-\x1f]+")


def _documents() -> Path:
    """The user's Documents folder as KiCad finds it (Windows: the Documents known folder)."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD),
                        ("d4", ctypes.c_ubyte * 8)]

        documents = GUID(0xFDD39AD0, 0x238F, 0x46AF, (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69,
                                                                           0xC7))  # FOLDERID_Documents
        buf = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(documents), 0, None, ctypes.byref(buf)) == 0:
            try:
                return Path(buf.value)
            finally:
                ctypes.windll.ole32.CoTaskMemFree(buf)
    return Path.home() / "Documents"


def third_party_default() -> Path:
    """KiCad's default KICADn_3RD_PARTY (the plugin and content manager's folder)."""
    if os.name == "nt" or sys.platform == "darwin":
        return _documents() / "KiCad" / KICAD_SETTINGS_VERSION / "3rdparty"
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data / "kicad" / KICAD_SETTINGS_VERSION / "3rdparty"


def kicad_variables() -> dict:
    """Path variables as KiCad sees them, lowest precedence first: this installation's defaults, then the
    user's KiCad settings (kicad_common.json environment.vars); the process environment wins over both
    (looked up when used)."""
    major = MAJOR
    out = {f"KICAD{major}_{name}": {"value": str(KICAD_SHARE / sub),
                                    "from": f"KiCad default for this installation ({KICAD_SHARE})"}
           for name, sub in (("SYMBOL_DIR", "symbols"), ("FOOTPRINT_DIR", "footprints"),
                             ("3DMODEL_DIR", "3dmodels"), ("TEMPLATE_DIR", "template"))}
    out[f"KICAD{major}_3RD_PARTY"] = {"value": str(third_party_default()),
                                      "from": "KiCad default (the plugin and content manager's folder)"}
    common = USER_CONFIG / "kicad_common.json"
    try:
        settings = read_json(common, {})
    except (OSError, ValueError):
        settings = {}
    env = (settings.get("environment") or {}) if isinstance(settings, dict) else {}
    for k, v in ((env.get("vars") or {}) if isinstance(env, dict) else {}).items():
        if isinstance(v, str):
            out[k] = {"value": v, "from": f"KiCad settings {common} (environment.vars)"}
    return out


class FootprintResolver:
    """Shared KiCad fp-lib-table resolver usable by both library runs (`Scope`) and project runs (`kai pcb sync`).
    `table_name` selects the sym-lib-table instead for callers that need only the rows (check_inputs).

    Resolves project fp-lib-table over global fp-lib-table with KiCad path variable substitution
    (${KIPRJMOD}, ${KICADn_*}, kicad_common.json environment.vars, .kicad_pro text_variables),
    enforces path_hazard and unlinked-path boundaries, and pins resolved `.kicad_mod` byte SHA-256.
    """

    def __init__(self, project_dir: Path | None, pro_path: Path | None = None, *,
                 user_config: Path | None = None, redirect=None, check_roots: tuple[Path, ...] = (),
                 strict_unlinked: bool = True, load_project_table: bool = True,
                 table_name: str = "fp-lib-table"):
        self.project_dir = Path(project_dir) if project_dir is not None else None
        self.pro_path = Path(pro_path) if pro_path is not None else None
        self.kiprjmod = self.project_dir
        self._redirect = redirect
        self._check_roots = tuple(r for r in check_roots if r is not None)
        self._strict_unlinked = strict_unlinked
        self.vars = kicad_variables()
        if self.pro_path is not None:
            settings = read_json(self.pro_path, {})
            if isinstance(settings, dict):
                for name, value in (settings.get("text_variables") or {}).items():
                    if isinstance(value, str):
                        self.vars[name] = {"value": value, "from": f"project {self.pro_path} text_variables"}
        self.used: dict = {}
        self.undefined: dict = {}
        self.not_expanded: dict = {}
        self.tables: list = []
        self.project_rows: dict = {}
        self.global_rows: dict = {}
        self._hash_cache: dict[str, str] = {}
        if load_project_table and self.project_dir is not None:
            p = self.project_dir / table_name
            if p.is_file():
                self.load_table(p, self.project_rows, self.kiprjmod, f"project table {p}", set(), source="project")
        cfg = USER_CONFIG if user_config is None else Path(user_config)
        g = cfg / table_name
        if g.is_file():  # KiCad expands ${KIPRJMOD} in global rows to the open project's folder
            self.load_table(g, self.global_rows, self.kiprjmod, f"global table {g}", set(), source="global")

    def _value(self, name: str) -> tuple[str, str] | None:
        if name in os.environ:
            return os.environ[name], "process environment (overrides KiCad settings)"
        if name in self.vars:
            return self.vars[name]["value"], self.vars[name]["from"]
        m = _FALLBACK.fullmatch(name)
        base = "3DMODEL_DIR" if name == "KISYS3DMOD" else m.group(1) if m else None
        target = f"KICAD{MAJOR}_{base}" if base else None
        if target and target != name and (hit := self._value(target)):
            return hit[0], f"KiCad {MAJOR} fallback for {name} -> {target}: {hit[1]}"
        return None

    def expand(self, s: str, kiprjmod: Path | None = None) -> tuple[str | None, list[str], list[str]]:
        missing, foreign, active = [], [], set()

        def sub(m) -> str:
            name = m.group(1) if m.group(1) is not None else m.group(2)
            if name in active:
                missing.append(name)
                self.undefined[name] = self.undefined.get(name, 0) + 1
                return m.group(0)
            hit = None
            if name == "KIPRJMOD":
                if kiprjmod is not None:
                    hit = str(kiprjmod), "the project or lib table's own folder"
            elif _KICAD_NAME.fullmatch(name) or name in self.vars:
                hit = self._value(name)
            elif name in os.environ:
                foreign.append(name)
                self.not_expanded[name] = self.not_expanded.get(name, 0) + 1
                return m.group(0)
            if hit is None:
                missing.append(name)
                self.undefined[name] = self.undefined.get(name, 0) + 1
                return m.group(0)
            rec = self.used.setdefault(name, {"value": hit[0], "from": hit[1], "uses": 0})
            rec["uses"] += 1
            active.add(name)
            value = _VAR.sub(sub, hit[0])
            active.remove(name)
            return value

        out = _VAR.sub(sub, s)
        return (None if missing or foreign else out), missing, foreign

    @staticmethod
    def _not_expanded(names: list[str]) -> str:
        return (f"uses environment variable(s) {', '.join(sorted(set(names)))} that are not KiCad path variables: "
                "kai does not expand them (their values stay out of the reports)")

    def _apply_redirect(self, p: Path) -> Path:
        return self._redirect(p) if self._redirect is not None else p

    def check_file(self, p: Path) -> tuple[bool | None, str]:
        if hazard := path_hazard(str(p)):
            return None, f"{p} is a {hazard}: not touched"
        if not p.is_absolute():
            return None, f"{p} is a relative path: not checked"
        if self._strict_unlinked and not inside_unlinked(p, Path(p.anchor)):
            return None, f"{p} is reached through a link or junction: not followed"
        a = os.path.normcase(os.path.abspath(p))
        for root in self._check_roots:
            r = os.path.normcase(os.path.abspath(root))
            try:
                within = a.startswith(r + os.sep) or inside(p, root)
            except (OSError, ValueError):
                within = True
            if within:
                if not inside_unlinked(p, root):
                    return None, f"{p} is reached through a link or junction: not followed"
                break
        return p.is_file(), ""

    def load_table(self, path: Path, rows: dict, kiprjmod: Path | None, label: str, seen: set, *,
                   source: str = "project") -> None:
        ok, why = self.check_file(path)
        if not ok:
            self.tables.append({"table": label, "path": str(path), "error": why or "table does not exist"})
            return
        key = os.path.normcase(os.path.realpath(path))
        if key in seen:
            return
        seen.add(key)
        rec = {"table": label, "path": str(path), "libraries": 0}
        self.tables.append(rec)
        try:
            root, _ = parse_sexpr(_read_text(path))
        except (OSError, SexprError) as exc:
            rec["error"] = str(exc)
            return
        for lib in _children(root, "lib"):
            fields = {c[0]: c[1] for c in lib[1:]
                      if isinstance(c, list) and len(c) > 1 and isinstance(c[0], str) and isinstance(c[1], str)}
            name, typ, uri = fields.get("name"), fields.get("type", "KiCad"), fields.get("uri", "")
            if not name:
                rec.setdefault("rows_skipped", []).append("a row without a plain name field")
                continue
            if _children(lib, "disabled"):
                continue
            expanded, missing, foreign = self.expand(uri, kiprjmod)
            hazard = None
            if expanded is not None:
                hazard = path_hazard(expanded) or (None if Path(expanded).is_absolute() else "relative path")
            resolved_path = self._apply_redirect(Path(expanded)) if expanded is not None and not hazard else None
            if typ == "Table":  # a nested table in the source is read from its run copy too
                ok, why = self.check_file(resolved_path) if resolved_path is not None else (None, hazard or "")
                if ok:
                    self.load_table(resolved_path, rows, kiprjmod, f"{label} > {name}", seen, source=source)
                else:
                    rec.setdefault("nested_tables_not_read", []).append(
                        f"{name}: {uri}" + (f" ({why})" if why else "")
                        + (f" ({self._not_expanded(foreign)})" if foreign else "")
                        + (f" (undefined variable(s) {', '.join(missing)})" if missing else ""))
                continue
            rec["libraries"] += 1
            rows.setdefault(name, {"type": typ, "uri": uri, "table": label, "source_table": source,
                                   "missing": missing, "foreign": foreign, "hazard": hazard, "path": resolved_path})

    def _file_sha256(self, path: Path) -> str:
        key = os.path.normcase(os.path.abspath(path))
        if key not in self._hash_cache:
            self._hash_cache[key] = sha256_file(path)
        return self._hash_cache[key]

    def resolve(self, ref: str, *, include_hash: bool = False) -> dict:
        if ":" not in ref:
            return {"status": "unresolved", "reason": "no library nickname (KiCad expects Library:Footprint)"}
        nick, name = ref.split(":", 1)
        if not _PLAIN_NAME.fullmatch(name) or name in (".", ".."):
            return {"status": "unresolved", "lib_nickname": nick, "fp_name": name,
                    "reason": f"footprint name {name!r} is not a plain name (no path "
                              "separators, drive or stream colons, '.' or '..')"}
        for source_label, rows in (("project", self.project_rows), ("global", self.global_rows)):
            row = rows.get(nick)
            if row is None:
                continue
            where = f"{nick} from the {row['table']}"
            if row["type"] != "KiCad":
                return {"status": "unchecked", "lib_nickname": nick, "fp_name": name,
                        "reason": f"{where} is a {row['type']} library (kai checks KiCad .pretty libraries only)"}
            if row["foreign"]:
                return {"status": "unchecked", "lib_nickname": nick, "fp_name": name,
                        "reason": f"{where}: uri {row['uri']} {self._not_expanded(row['foreign'])}"}
            if row["missing"]:
                return {"status": "unresolved", "lib_nickname": nick, "fp_name": name,
                        "reason": f"{where}: uri {row['uri']} uses undefined variable(s) {', '.join(row['missing'])}"}
            if row["hazard"]:
                return {"status": "unchecked", "lib_nickname": nick, "fp_name": name,
                        "reason": f"{where}: uri {row['uri']} is a {row['hazard']}: not touched"}
            f = row["path"] / f"{name}.kicad_mod"
            ok, why = self.check_file(f)
            if ok:
                out = {"status": "resolved", "via": where, "path": str(f),
                       "lib_nickname": nick, "fp_name": name,
                       "pretty_dir": str(row["path"]), "mod_path": str(f),
                       "source_table": row.get("source_table", source_label)}
                if include_hash:
                    out["mod_sha256"] = self._file_sha256(f)
                return out
            if ok is None:
                return {"status": "unchecked", "lib_nickname": nick, "fp_name": name,
                        "reason": f"{where}: {why}"}
            return {"status": "unresolved", "lib_nickname": nick, "fp_name": name,
                    "reason": f"{where} ({row['path']}) has no footprint {name}"}
        return {"status": "unresolved", "lib_nickname": nick, "fp_name": name,
                "reason": f"library nickname {nick} is in neither the project's nor global fp-lib-table"}

    def model_path(self, raw: str, embedded: set) -> dict | Path:
        """The absolute path a footprint's 3D model reference names, or its verdict when there is none to look at."""
        s = raw.strip()
        if s.startswith("kicad-embed://"):
            name = s[len("kicad-embed://"):]
            return ({"status": "resolved", "via": "embedded in the footprint"} if name in embedded else
                    {"status": "unresolved", "reason": f"embedded file {name} is not in the footprint"})
        if self.kiprjmod is None and re.search(r"\$[{(]KIPRJMOD[})]", s):
            return {"status": "unchecked", "context_required": True,
                    "reason": "${KIPRJMOD} depends on the project the footprint is used in"}
        expanded, missing, foreign = self.expand(s, self.kiprjmod)
        if foreign:
            return {"status": "unchecked", "reason": self._not_expanded(foreign)}
        if missing:
            return {"status": "unresolved", "reason": f"undefined variable(s) {', '.join(missing)}"}
        if re.match(r"^:?[^:/\\]+:", expanded) and not re.match(r"^[A-Za-z]:[\\/]", expanded):
            return {"status": "unchecked", "reason": "3D search-path alias (ALIAS:path) from KiCad's 3D "
                                                     "settings, not checked"}
        if hazard := path_hazard(expanded):
            return {"status": "unchecked", "reason": f"{expanded} is a {hazard}: not touched"}
        p = Path(expanded)
        if not p.is_absolute():
            base, _missing, _foreign = self.expand(f"${{KICAD{MAJOR}_3DMODEL_DIR}}")
            if base is None:
                return {"status": "unresolved", "reason": "relative path and no 3D model folder variable"}
            p = Path(base) / expanded  # KiCad's legacy fallback for relative model paths
        return p

    def model_file(self, p: Path) -> dict:
        ok, why = self.check_file(p)
        if ok:
            return {"status": "resolved", "via": "path", "path": str(p)}
        if ok is None:
            return {"status": "unchecked", "reason": why}
        return {"status": "unresolved", "reason": f"{p} does not exist"}

    def model(self, raw: str, embedded: set) -> dict:
        """Resolution of a footprint's 3D model reference: resolved, unresolved or unchecked."""
        p = self.model_path(raw, embedded)
        return p if isinstance(p, dict) else self.model_file(p)


def resolve_footprint(fpid: str, project_dir: Path, pro_path: Path | None = None, *,
                      resolver: FootprintResolver | None = None) -> dict:
    """Resolve `Library:Footprint` for a project run and pin its `.kicad_mod` template SHA-256."""
    res = resolver if resolver is not None else FootprintResolver(project_dir, pro_path)
    return res.resolve(fpid, include_hash=True)


class Scope:
    """Reference resolution for one tree (work/ or original/) of a library run.

    Library scope uses run tables, global tables and run .pretty names. Consumer scope uses project tables
    over global tables and the project's variables, without inventing nickname registrations. Source-library
    paths redirect to this tree in both scopes."""

    def __init__(self, run: Run, tree: str, consumer: Path | None = None):
        self.tree = run.tree(tree)
        self.consumer = consumer
        self.kiprjmod = consumer.parent if consumer else None
        self.rel = run.meta["copied_dirs"][0]
        # a source root kai must not look at (a UNC path, or a copy inside the workbench) is never redirected from
        self.src = None if project.source_root_problem(run.meta) else Path(run.meta["source_root"]) / self.rel
        self.models_copied = bool(run.meta.get("models_copied"))
        self.libs = libraries(self.tree, run.meta["copied_dirs"])
        self._resolver = FootprintResolver(
            self.kiprjmod, consumer, redirect=self.redirect,
            check_roots=(self.tree, self.src), strict_unlinked=bool(consumer),
            load_project_table=bool(consumer),
        )
        self.vars = self._resolver.vars
        self.used = self._resolver.used
        self.undefined = self._resolver.undefined
        self.not_expanded = self._resolver.not_expanded
        self.tables = self._resolver.tables
        self.run_rows = self._resolver.project_rows
        self.global_rows = self._resolver.global_rows
        if not consumer:
            for rel, p in sorted(self.libs["tables"].items()):
                if p.name == "fp-lib-table":
                    self._resolver.load_table(p, self.run_rows, p.parent, f"run table {rel}", set(), source="run")
        self.stems = {} if consumer else {Path(rel).stem: self.tree / rel for rel in self.libs["fp"]}

    def _value(self, name: str) -> tuple[str, str] | None:
        """(value, where it came from) of a KiCad variable: the process environment overrides kicad_common.json
        (KiCad does the same), then the installation defaults, then KiCad's versioned fallback."""
        return self._resolver._value(name)

    def expand(self, s: str, kiprjmod: Path | None = None) -> tuple[str | None, list[str], list[str]]:
        """(the expanded string, or None; undefined variables; set environment variables kai does not expand
        because they are not KiCad variables)."""
        return self._resolver.expand(s, kiprjmod)

    @staticmethod
    def _not_expanded(names: list[str]) -> str:
        return FootprintResolver._not_expanded(names)

    def redirect(self, p: Path) -> Path:
        """A path in the source library -> the same path in this tree; anything else unchanged. Only a local
        absolute path is looked at (path_hazard)."""
        if self.src is None or path_hazard(str(p)) or not p.is_absolute():
            return p
        try:
            if inside(p, self.src):
                return self.tree / self.rel / os.path.relpath(os.path.realpath(p), os.path.realpath(self.src))
        except (OSError, ValueError):
            pass
        return p

    def check_file(self, p: Path) -> tuple[bool | None, str]:
        """(p is a file, or None when kai does not look; why not). UNC, device, drive-relative, root-relative and
        stream paths are never touched; a path in this tree or in the source is looked at only when no link or
        junction lies on the way."""
        return self._resolver.check_file(p)

    def _load_table(self, path: Path, rows: dict, kiprjmod: Path | None, label: str, seen: set) -> None:
        self._resolver.load_table(path, rows, kiprjmod, label, seen)

    def footprint(self, ref: str) -> dict:
        if ":" not in ref:
            return {"status": "unresolved", "reason": "no library nickname (KiCad expects Library:Footprint)"}
        nick, name = ref.split(":", 1)
        if not _PLAIN_NAME.fullmatch(name) or name in (".", ".."):
            return {"status": "unresolved", "reason": f"footprint name {name!r} is not a plain name (no path "
                                                      "separators, drive or stream colons, '.' or '..')"}
        if nick in self.run_rows or nick in self.global_rows:
            res = self._resolver.resolve(ref, include_hash=False)
            if res["status"] == "resolved":
                return {"status": "resolved", "via": res["via"], "path": res["path"]}
            return {"status": res["status"], "reason": res["reason"]}
        lib = self.stems.get(nick)
        if lib is not None:
            f = lib / f"{name}.kicad_mod"
            where = f"run library {lib.relative_to(self.tree).as_posix()}"
            ok, why = self.check_file(f)
            if ok:
                return {"status": "resolved", "via": where, "path": str(f)}
            if ok is None:
                return {"status": "unchecked", "reason": f"{where}: {why}"}
            return {"status": "unresolved", "reason": f"{where} has no footprint {name}"}
        return {"status": "unresolved", "reason": f"library nickname {nick} is in neither the run's libraries nor "
                                                  f"any lib table in scope"}

    def model(self, raw: str, embedded: set) -> dict:
        p = self._resolver.model_path(raw, embedded)
        if isinstance(p, dict):
            return p
        q = self.redirect(p)
        if q != p:
            ok, why = self.check_file(q)
            if ok:
                return {"status": "resolved", "via": "run copy of the source library", "path": str(q)}
            if ok is None:
                return {"status": "unchecked", "reason": why}
            if not self.models_copied and q.name.lower().endswith(MODEL_SUFFIXES):
                ok, why = self.check_file(p)
                if ok:
                    return {"status": "resolved", "via": "source library (3D models are not copied into the run)",
                            "path": str(p)}
                if ok is None:
                    return {"status": "unchecked", "reason": why}
            return {"status": "unresolved", "reason": f"{p} lies in the source library; its run copy {q} does not "
                                                      "exist"}
        return self._resolver.model_file(p)


def references(scope: Scope) -> tuple[list[dict], list[dict]]:
    """(every reference with its resolution, libraries/footprints whose references could not be read)."""
    refs, unread = [], []
    for rel, path in sorted(scope.libs["sym"].items()):
        info = read_symbol_lib(path)
        if "error" in info:
            unread.append({"file": rel, "error": info["error"]})
            continue
        for name, form in info["symbols"].items():
            fp = symbol_properties(form).get("Footprint", "").strip()
            if fp:
                refs.append({"kind": "footprint", "item": f"{rel}:{name}", "ref": fp, **scope.footprint(fp)})
            for ext in _children(form, "extends"):
                parent = ext[1] if len(ext) > 1 and isinstance(ext[1], str) else None
                if parent is None:
                    refs.append({"kind": "extends", "item": f"{rel}:{name}", "ref": str(ext)[:80],
                                 "status": "unresolved", "reason": "malformed extends form: no parent name"})
                    continue
                refs.append({"kind": "extends", "item": f"{rel}:{name}", "ref": parent,
                             **({"status": "resolved", "via": "same library"} if parent in info["symbols"] else
                                {"status": "unresolved", "reason": f"parent symbol {parent} is not in {rel}"})})
    for lib, files in sorted(scope.libs["fp"].items()):
        for name, path in sorted(files.items()):
            info = read_footprint(path)
            item = f"{lib}/{name}.kicad_mod"
            if "error" in info:
                unread.append({"file": item, "error": info["error"]})
                continue
            for m in info["models"]:
                refs.append({"kind": "model", "item": item, "ref": m, **scope.model(m, info["embedded"])})
    return refs, unread


def _key(r: dict) -> tuple:
    return r["kind"], r["item"], r["ref"]


def projects_below(root: Path, skipped: list | None = None) -> list[Path]:
    """The .kicad_pro files below root kai may read as consumers; none for a drive root, which is not searched.
    Links and junctions are not followed but appended to `skipped`."""
    if root.parent == root:
        return []
    skip = {d.lower() for d in COPY_EXCLUDE_DIRS} | {"runs", "archive", ".venv", "backups"}
    pros = _walk(root, skipped, lambda n: n.lower() not in skip and not n.lower().endswith("-backups"),
                 lambda n: n.endswith(".kicad_pro"))
    return [pro for pro in pros if not project.target_problem(pro)]


def named_project(value) -> Path:
    """The .kicad_pro an explicit --project names: the file, or the only one of a folder."""
    pro = Path(os.path.abspath(value))
    project.check_target(pro, "consuming project")
    if pro.is_dir():
        pros = sorted(pro.glob("*.kicad_pro"))
        if len(pros) != 1:
            die(f"consuming project folder needs exactly one .kicad_pro: {pro}")
        pro = pros[0]
        project.check_target(pro, "consuming project")
    if pro.suffix != ".kicad_pro" or not pro.is_file():
        die(f"consuming project not found: {pro}")
    return pro


def consuming_projects(run: Run, explicit=()) -> list[dict]:
    """Discover consumers below the source root's parent; explicit projects extend that bounded search.

    Tables are compared after variable expansion and source-to-run redirection, not by nickname or URI text.
    """
    found = {}
    scope = Scope(run, "original")
    if scope.src is not None:
        for pro in projects_below(Path(run.meta["source_root"]).parent):
            ps = Scope(run, "original", pro)
            rows = {}
            for name in TABLES:
                table = pro.parent / name
                if table.is_file():
                    ps._load_table(table, rows, pro.parent, f"project table {table}", set())
                    for row in rows.values():
                        p = row["path"]
                        if p is not None and (p == ps.tree / ps.rel or inside(p, ps.tree / ps.rel)):
                            found[str(pro.resolve())] = {"project": str(pro.resolve()), "discovered": True}
                    rows = {}
    for value in explicit:
        pro = named_project(value)
        found.setdefault(str(pro.resolve()), {"project": str(pro.resolve()), "discovered": False})
    return [found[k] for k in sorted(found)]


def scoped_references(run: Run, tree: str, consumers: list[dict]) -> tuple[list[dict], list, Scope]:
    own = Scope(run, tree)
    refs, unread = references(own)
    projects = {}
    for rec in consumers:
        pro = rec["project"]
        rs, errors = references(Scope(run, tree, Path(pro)))
        projects[pro] = {_key(r): r for r in rs}
        unread.extend({**e, "project": pro} for e in errors)
    for r in refs:
        scopes = {"library": {k: v for k, v in r.items() if k not in ("kind", "item", "ref")}}
        scopes.update({pro: {k: v for k, v in rs[_key(r)].items() if k not in ("kind", "item", "ref")}
                       for pro, rs in projects.items()})
        resolved = [pro for pro in projects if scopes[pro]["status"] == "resolved"]
        unresolved = [pro for pro in projects if scopes[pro]["status"] != "resolved"]
        statuses = [s["status"] for s in scopes.values()]
        if projects and scopes["library"].get("context_required"):
            statuses = [scopes[pro]["status"] for pro in projects]
        status = ("portability" if unresolved else "resolved") if "resolved" in statuses else (
            "unchecked" if "unchecked" in statuses else "unresolved")
        r.update(status=status, scopes=scopes, resolved_projects=resolved, unresolved_projects=unresolved)
        if status == "unresolved" and projects:
            r["reason"] = "; ".join(f"{name}: {s.get('reason', s['status'])}" for name, s in scopes.items())
        elif status == "unchecked" and "reason" not in r:
            r["reason"] = "no confirmed resolution; at least one scope could not be checked"
    return refs, unread, own


def _table_text(kind: str, rows: dict) -> str:
    def quote(s):
        return json.dumps(str(s), ensure_ascii=False)
    entries = []
    for name, row in sorted(rows.items()):
        uri = str(row["path"]) if row["path"] is not None else row["uri"]
        entries.append(f'(lib (name {quote(name)}) (type {quote(row["type"])}) (uri {quote(uri)}) '
                       '(options "") (descr ""))')
    return f'({kind}_lib_table (version 7)\n' + "\n".join(entries) + "\n)\n"


def _consumer_copy(run: Run, pro: Path, tree: str, dest: Path) -> Path:
    """Copy all schematic dependencies and flatten tables; only the scratch copy can be loaded by KiCad."""
    scope = Scope(run, tree, pro)
    dest.mkdir()
    settings = read_json(pro, {})
    for name, value in list((settings.get("text_variables") or {}).items()):
        expanded, missing, foreign = scope.expand(value, pro.parent)
        if missing or foreign:
            raise ValueError(f"project variable {name} cannot be expanded")
        settings["text_variables"][name] = expanded
    write_json(dest / pro.name, settings)
    sheets = {}
    pattern = re.compile(r'(\(property\s+"Sheet ?file"\s+)"((?:[^"\\]|\\.)*)"')

    def copy_sheet(source: Path, name: str) -> Path:
        source = Path(os.path.abspath(source))
        if source in sheets:
            return sheets[source]
        if path_hazard(str(source)) or not inside_unlinked(source, Path(source.anchor)):
            raise ValueError(f"unsafe schematic dependency: {source}")
        text = _read_text(source)
        parse_sexpr(text)
        target = dest / name
        sheets[source] = target

        def replace(m):
            value, missing, foreign = scope.expand(_unescape(m.group(2)), pro.parent)
            if missing or foreign or path_hazard(value):
                raise ValueError(f"unsafe or undefined sheet path: {m.group(2)}")
            child = copy_sheet(source.parent / value, f"sheet-{len(sheets)}.kicad_sch")
            return m.group(1) + json.dumps(child.name)

        write_text(target, pattern.sub(replace, text))
        return target

    sch = copy_sheet(pro.with_suffix(".kicad_sch"), pro.with_suffix(".kicad_sch").name)
    for kind in ("sym", "fp"):
        rows = {}
        for table in (pro.parent / f"{kind}-lib-table", USER_CONFIG / f"{kind}-lib-table"):
            if table.is_file():
                scope._load_table(table, rows, pro.parent, str(table), set())  # global rows: ${KIPRJMOD} too
        errors = [r for r in scope.tables if r.get("error") or r.get("nested_tables_not_read")]
        if errors:
            raise ValueError(f"library tables could not be read: {errors}")
        if any(r["missing"] or r["foreign"] or r["hazard"] for r in rows.values()):
            raise ValueError(f"{kind} table has an undefined, unsupported or unsafe URI")
        write_text(dest / f"{kind}-lib-table", _table_text(kind, rows))
    return sch


def library_impact(run: Run, consumers: list[dict]) -> dict:
    from . import kicli
    base = run.path / "scratch" / "library-impact"
    if not inside_unlinked(base, run.path):
        die(f"unsafe library impact directory: {base}")
    base.mkdir(exist_ok=True)
    session = Path(tempfile.mkdtemp(prefix="compare-", dir=base))
    result = {"at": now(), "run": run.path.name, "work_digest": work_digest(run), "projects": [], "complete": True}
    lines = [f"# Consuming-project ERC library comparison: {run.path.name}", "",
             "Scratch copies only; unrelated ERC findings are counted but not shown. Not a design gate.", ""]
    for i, consumer in enumerate(consumers):
        row = dict(consumer)
        for tree in ("original", "work"):
            try:
                sch = _consumer_copy(run, Path(consumer["project"]), tree, session / f"{i}-{tree}")
                output = sch.parent / "erc.json"
                rec = kicli.execute(run, ["sch", "erc", "--format", "json", "--severity-all",
                                         "-o", str(output), str(sch)], timeout=600)
                write_json(sch.parent / "execution.json", rec)
                if rec["rc"] != 0:
                    raise ValueError(f"ERC exited {rec['rc']}: {rec['stderr'].strip()}")
                raw = read_json(output)
                if not isinstance(raw, dict) or not isinstance(raw.get("sheets"), list):
                    raise ValueError("ERC did not produce a valid schematic JSON report")
                violations = [{**v, "sheet": s.get("path", "")} for s in raw["sheets"]
                              for v in s.get("violations", [])]
                findings = [v for v in violations if v.get("type") in
                            ("lib_symbol_issues", "lib_symbol_mismatch", "lib_symbol_missing",
                             "footprint_link_issues")]
                row[tree] = {"total": len(violations), "findings": findings,
                             "by_type": dict(collections.Counter(v["type"] for v in findings)),
                             "report": str(output), "ignored_checks": raw.get("ignored_checks", [])}
            except (OSError, ValueError, kicli.Refused) as exc:
                row[tree] = {"error": str(exc)}
                result["complete"] = False
        result["projects"].append(row)
        lines.append(f"## {consumer['project']}")
        for tree in ("original", "work"):
            check = row[tree]
            lines.append(f"- {tree}: " + (check["error"] if "error" in check else
                         f"{len(check['findings'])} library findings ({check['total']} total ERC violations)"))
            for v in check.get("findings", []):
                lines.append(f"  - {v['type']}: {v.get('description', '')}; "
                             + "; ".join(x.get("description", "") for x in v.get("items", [])))
        lines.append("")
    write_json(run.reports / "library-impact.json", result)
    write_text(run.reports / "library-impact.md", "\n".join(lines))
    run.journal("library-impact", projects=len(consumers), complete=result["complete"])
    return {"complete": result["complete"], "projects": len(consumers),
            "report": str(run.reports / "library-impact.json"),
            "summary": str(run.reports / "library-impact.md")}


# --------------------------------------------------------------------------
# changes vs original
# --------------------------------------------------------------------------

def _forms(path: Path) -> tuple[dict | None, int | None]:
    info = read_symbol_lib(path)
    return (None if "error" in info else info["symbols"]), info.get("version")


def changes(work: dict, original: dict) -> dict:
    symbols = []
    for rel in sorted(set(work["sym"]) | set(original["sym"])):
        a, b = original["sym"].get(rel), work["sym"].get(rel)
        if a and b and sha256_file(a) == sha256_file(b):
            continue
        sa, va = _forms(a) if a else ({}, None)
        sb, vb = _forms(b) if b else ({}, None)
        entry = {"library": rel, "status": "added" if a is None else "removed" if b is None else "changed"}
        if sa is None or sb is None:
            entry["note"] = "could not be parsed: compared as a whole file"
        else:
            entry.update(added=sorted(set(sb) - set(sa)), removed=sorted(set(sa) - set(sb)),
                         changed=sorted(n for n in set(sa) & set(sb) if sa[n] != sb[n]))
            if a and b and va != vb:
                entry["format"] = f"{va} -> {vb}"
        symbols.append(entry)
    footprints = []
    for rel in sorted(set(work["fp"]) | set(original["fp"])):
        a, b = original["fp"].get(rel, {}), work["fp"].get(rel, {})
        entry = {"library": rel, "status": "added" if not a else "removed" if not b else "changed",
                 "added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)),
                 "changed": sorted(n for n in set(a) & set(b) if sha256_file(a[n]) != sha256_file(b[n]))}
        if entry["added"] or entry["removed"] or entry["changed"]:
            footprints.append(entry)
    wo = {**work["tables"], **work["other"]}
    oo = {**original["tables"], **original["other"]}
    other = {"added": sorted(set(wo) - set(oo)), "removed": sorted(set(oo) - set(wo)),
             "changed": sorted(r for r in set(wo) & set(oo) if sha256_file(wo[r]) != sha256_file(oo[r]))}
    return {"basis": "work/ vs original/: symbols compared per symbol (layout ignored), footprints per file "
                     "(SHA-256), other files by SHA-256", "symbols": symbols, "footprints": footprints,
            "other_files": other}


# --------------------------------------------------------------------------
# libcheck, verdict, final, status, next step
# --------------------------------------------------------------------------

def work_digest(run: Run) -> str:
    work = run.tree("work")
    h = hashlib.sha256()
    for p in sorted(_iter_tree(work)):
        h.update(f"{p.relative_to(work).as_posix()}\0{sha256_file(p)}\n".encode())
    return h.hexdigest()


def libcheck(run: Run, explicit=()) -> dict:
    consumers = consuming_projects(run, [*run.meta.get("library_projects", []), *explicit])
    rels = run.meta["copied_dirs"]
    work, original = libraries(run.tree("work"), rels), libraries(run.tree("original"), rels)
    load = load_check(run, work, original)
    wrefs, unread, ws = scoped_references(run, "work", consumers)
    orefs, _, _ = scoped_references(run, "original", consumers)
    old = {_key(r) for r in orefs if r["status"] == "unresolved"}
    unresolved = [{**r, "pre_existing": _key(r) in old} for r in wrefs if r["status"] == "unresolved"]
    formats = run.meta.get("file_formats") or {}
    current = library_formats(work, formats.get("installed") or {}, formats.get("kicad"))
    result = {
        "at": now(), "run": run.path.name, "kicad": formats.get("kicad"), "work_digest": work_digest(run),
        "inventory": inventory(work),
        "consuming_projects": consumers,
        "load": load,
        "references": {
            "resolved": sum(r["status"] == "resolved" for r in wrefs),
            "all": wrefs,
            "portability": [r for r in wrefs if r["status"] == "portability"],
            "unresolved": unresolved,
            "new_unresolved": sum(not u["pre_existing"] for u in unresolved),
            "pre_existing_unresolved": sum(u["pre_existing"] for u in unresolved),
            "unchecked": [r for r in wrefs if r["status"] == "unchecked"],
            "unreadable": unread,
            "variables": dict(sorted(ws.used.items())), "undefined_variables": dict(sorted(ws.undefined.items())),
            "not_expanded_variables": sorted(ws.not_expanded),
            "lib_tables": ws.tables,
            "scope_note": "Each reference is checked in the library's own scope and each consuming project. "
                          "Project tables override global tables; project variables and KIPRJMOD use that project. "
                          "Source-library paths redirect to the run copy. Partial resolution is a portability "
                          "warning, not unresolved. pre_existing = the same item/reference resolves nowhere "
                          "in original/ too. Unsafe or unsupported paths remain unchecked.",
        },
        "changes": changes(work, original),
        "formats": {"source": formats.get("libraries", []), "work": current["libraries"],
                    "installed": formats.get("installed")},
        "warnings": library_warnings(formats),
    }
    result["clean"] = bool(load["ran"]) and not load["failed"] and not result["references"]["new_unresolved"]
    write_json(run.reports / "libcheck.json", result)
    write_text(run.reports / "libcheck.md", _markdown(run, result))
    run.journal("libcheck", clean=result["clean"], load_failed=len(load["failed"]),
                new_unresolved=result["references"]["new_unresolved"], work_digest=result["work_digest"])
    return result


def _markdown(run: Run, r: dict) -> str:
    t, refs, ch = r["inventory"]["totals"], r["references"], r["changes"]
    lines = [f"# Library check: {run.path.name}", "",
             f"- Source (read-only): `{run.meta.get('source_library')}`",
             f"- KiCad: {r['kicad'] or 'unknown'}; checked {r['at']}",
             f"- Libraries: {t['symbol_libraries']} symbol ({t['symbols']} symbols), "
             f"{t['footprint_libraries']} footprint ({t['footprints']} footprints)", "", "## Load", ""]
    load = r["load"]
    if not load["ran"]:
        lines.append(f"- NOT RUN: {load['error']}")
    elif not load["failed"]:
        lines.append(f"- all {len(load['libraries'])} libraries load")
    for f in load["failed"]:
        items = f.get("failing_symbols") or f.get("failing_footprints") or []
        lines.append(f"- FAILS: `{f['library']}`" + (" (also in the original)" if f.get("pre_existing") else "")
                     + (f": {', '.join(items[:20])}" if items else "")
                     + (f"; library-wide: {f['library_wide']}" if f.get("library_wide") else "")
                     + (f"; hint: {f['parse_hint']}" if f.get("parse_hint") else ""))
    lines += ["", "## References", "",
              f"- resolved {refs['resolved']}, new unresolved {refs['new_unresolved']}, pre-existing unresolved "
              f"{refs['pre_existing_unresolved']}, unchecked {len(refs['unchecked'])}"]
    for u in refs["unresolved"][:50]:
        lines.append(f"- {'pre-existing' if u['pre_existing'] else 'NEW'} {u['kind']} `{u['item']}` -> "
                     f"`{u['ref']}`: {u['reason']}")
    for u in refs["portability"]:
        lines.append(f"- portability {u['kind']} `{u['item']}` -> `{u['ref']}`: resolves in "
                     f"{', '.join(u['resolved_projects']) or 'library scope only'}; not resolved in "
                     f"{', '.join(u['unresolved_projects'])}")
    lines += ["", "### Resolution scopes", ""]
    for u in refs["all"]:
        lines.append(f"- {u['kind']} `{u['item']}` -> `{u['ref']}`: {u['status']}")
        for name, scope in u["scopes"].items():
            lines.append(f"  - {name}: {scope['status']}; {scope.get('path') or scope.get('reason') or scope.get('via')}")
    if len(refs["unresolved"]) > 50:
        lines.append(f"- ... {len(refs['unresolved']) - 50} more in libcheck.json")
    for name, v in refs["variables"].items():
        lines.append(f"- variable `{name}` = `{v['value']}` ({v['from']})")
    for name in refs["undefined_variables"]:
        lines.append(f"- variable `{name}` is undefined")
    lines += ["", "## Changes vs original", ""]
    for s in ch["symbols"]:
        lines.append(f"- symbols `{s['library']}` ({s['status']}): +{len(s.get('added', []))} "
                     f"-{len(s.get('removed', []))} ~{len(s.get('changed', []))}" + (f" {s['note']}" if s.get("note")
                                                                                    else ""))
    for f in ch["footprints"]:
        lines.append(f"- footprints `{f['library']}` ({f['status']}): +{len(f['added'])} -{len(f['removed'])} "
                     f"~{len(f['changed'])}")
    o = ch["other_files"]
    lines.append(f"- other files: +{len(o['added'])} -{len(o['removed'])} ~{len(o['changed'])}")
    if r["warnings"]:
        lines += ["", "## File format", ""] + [f"- {w}" for w in r["warnings"]]
    return "\n".join(lines) + "\n"


def library_verdict(source: dict, check: dict) -> dict:
    """PASS only when the source library is unchanged since init, every work library loads in the installed
    KiCad and no reference became unresolved; pre-existing problems are notes."""
    reasons, notes = [], []
    if not source.get("source_unchanged"):
        files_ok, orig = source.get("source_files_unchanged"), source.get("original") or {}
        if source.get("source_root_problem"):
            reasons.append(f"the source was not checked: {source['source_root_problem']}")
        elif not files_ok:
            reasons.append(f"source library changed since init: {len(source.get('changed', []))} changed, "
                           f"{len(source.get('missing', []))} missing, {len(source.get('manifest_problems', []))} "
                           "manifest problem(s) (see reports/source-check.json)")
        if source.get("original_unchanged") is False:
            reasons.append("the run's original/ (the baseline of pre-existing vs new) no longer matches the init-time "
                           "manifest: " + ", ".join(f"{len(orig.get(k) or [])} {k}" for k in
                                                    ("changed", "missing", "added", "links", "shared",
                                                     "kind_mismatch")) + " (see reports/source-check.json)")
        if files_ok and source.get("original_unchanged") is not False:
            reasons.append("source check failed (see reports/source-check.json)")
    load = check["load"]
    if not load["ran"]:
        reasons.append(f"load check did not run: {load.get('error')}")
    for f in load["failed"]:
        items = f.get("failing_symbols") or f.get("failing_footprints") or []
        reasons.append(f"work library does not load in KiCad {check.get('kicad') or ''}".rstrip() + f": "
                       f"{f['library']}" + (f" ({', '.join(items[:10])})" if items else "")
                       + (" (library-wide)" if f.get("library_wide") else "")
                       + (" - also fails in the original" if f.get("pre_existing") else ""))
    refs = check["references"]
    for u in refs["unresolved"]:
        (notes if u["pre_existing"] else reasons).append(
            f"{'pre-existing' if u['pre_existing'] else 'new'} unresolved {u['kind']} reference: {u['item']} -> "
            f"{u['ref']}: {u['reason']}")
    for u in refs["unchecked"]:
        notes.append(f"unchecked {u['kind']} reference: {u['item']} -> {u['ref']}: {u['reason']}")
    for u in refs.get("portability", []):
        notes.append(f"portability {u['kind']} reference: {u['item']} -> {u['ref']}; not resolved in "
                     + ", ".join(u["unresolved_projects"]))
    for u in refs["unreadable"]:
        notes.append(f"references of {u['file']} not read by kai ({u['error']})")
    notes += check.get("warnings", [])
    if source.get("added"):
        notes.append(f"{len(source['added'])} path(s) added to the source since init (informational)")
    return {"status": "FAIL" if reasons else "PASS", "reasons": reasons, "notes": notes}


def cmd_libcheck(a) -> int:
    run = Run.resolve(a.run)
    explicit = getattr(a, "project", [])
    r = libcheck(run, explicit)
    if explicit:
        run.meta["library_projects"] = sorted(set(run.meta.get("library_projects", []))
                                              | {str(Path(p).resolve()) for p in explicit})
        run.save()
    impact = library_impact(run, r["consuming_projects"]) if getattr(a, "erc", False) else None
    print_json({"run": str(run.path), "clean": r["clean"], "report": str(run.reports / "libcheck.json"),
                "summary": str(run.reports / "libcheck.md"),
                "load_failed": [f["library"] for f in r["load"]["failed"]], "load_ran": r["load"]["ran"],
                "new_unresolved": r["references"]["new_unresolved"],
                "pre_existing_unresolved": r["references"]["pre_existing_unresolved"],
                "unchecked": len(r["references"]["unchecked"]),
                "portability": len(r["references"]["portability"]),
                "consuming_projects": r["consuming_projects"],
                "impact": impact,
                "changes": {"symbol_libraries": len(r["changes"]["symbols"]),
                            "footprint_libraries": len(r["changes"]["footprints"]),
                            "other_files": {k: len(v) for k, v in r["changes"]["other_files"].items()}},
                "warnings": r["warnings"]})
    return 0 if r["clean"] and (impact is None or impact["complete"]) else 1


def cmd_final(a) -> int:
    """`kai final` for a library run: a fresh libcheck plus the source check -> reports/final.json verdict."""
    from .source_apply import work_snapshot, work_stable
    run = Run.resolve(a.run)
    apply_work = work_snapshot(run)
    check = libcheck(run)
    source = project.verify_source(run)
    verdict = library_verdict({**source, "source_unchanged": source["source_acceptable"]}, check)
    checked_work = work_snapshot(run)
    stable = work_stable(apply_work, checked_work)
    if not stable:
        verdict["status"] = "FAIL"
        verdict["reasons"].append("work files changed during final")
    if source["approved_source_applies"]:
        verdict["notes"].append(f"{len(source['approved_source_applies'])} recorded approved source apply file(s)")
    final = {"kind": "library", "at": now(), "source_unchanged": source["source_unchanged"],
             **{k: source[k] for k in ("source_acceptable", "approved_source_applies",
                                      "unapproved_source_changes", "source_apply_record_errors")},
             "source_apply_work_files": checked_work, "source_apply_work_stable": stable,
             "source_added": source.get("added"), "work_digest": check["work_digest"],
             "libcheck": str(run.reports / "libcheck.json"), "load_failed": len(check["load"]["failed"]),
             "new_unresolved": check["references"]["new_unresolved"],
             "pre_existing_unresolved": check["references"]["pre_existing_unresolved"], "verdict": verdict}
    write_json(run.reports / "final.json", final)
    run.journal("final", verdict=verdict["status"])
    print_json(final)
    return 0 if verdict["status"] == "PASS" else 1


def cmd_status(a) -> int:
    from . import lifecycle  # lifecycle builds on this module; its next_step checks an interrupted close first
    run = Run.resolve(a.run)
    prof = run_profile(run)
    check = read_json(run.reports / "libcheck.json") or {}
    final = read_json(run.reports / "final.json") or {}
    print_json({"run": str(run.path), "kind": "library", "source_library": run.meta.get("source_library"),
                "source_exists": lifecycle.run_info(run.path)["source_exists"],
                "profile": prof.get("_chain"), "design_policy": prof.get("design_policy"),
                "inventory": (run.meta.get("inventory") or {}).get("totals"),
                "models_copied": run.meta.get("models_copied"),
                "libcheck": {"at": check.get("at"), "clean": check.get("clean")} if check else None,
                "final_verdict": final.get("verdict"), "closing": run.meta.get("closing"),
                "next_step": lifecycle.next_step(run, read_journal(run.path), final)})
    return 0


def next_step(run: Run, final: dict) -> dict:
    r = run.path.name
    check = read_json(run.reports / "libcheck.json")
    if not check:
        return {"command": f"kai libcheck {r}", "why": "no library check yet"}
    digest = work_digest(run)
    if check.get("work_digest") != digest:
        return {"command": f"kai libcheck {r}", "why": "the work libraries changed since the last libcheck"}
    if not check.get("clean"):
        return {"command": f"fix the libraries in work/, then kai libcheck {r}",
                "why": "the last libcheck found load failures or new unresolved references"}
    if final.get("verdict") and final.get("work_digest") == digest:
        if final["verdict"]["status"] == "PASS":
            return {"command": f"after the user confirms, kai close {r} --status done", "why": "final verdict PASS"}
        return {"command": f"fix the verdict reasons in work/, then kai final {r} (or, with the user's decision, "
                           f"kai close {r} --status blocked)",
                "why": "final verdict FAIL: " + "; ".join(final["verdict"].get("reasons", [])[:5])}
    return {"command": f"kai final {r}", "why": "libcheck clean"}
