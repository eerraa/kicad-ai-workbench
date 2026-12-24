"""What each KiCad check reads: one manifest for cache keys, result bindings and `kai status`.

DRC reads the board, project, custom rules, every sheet (schematic parity), the drawing sheet and the footprint
libraries the board names, through the project's fp-lib-table and then the global one. ERC reads the sheets, the
project, the drawing sheet, the symbol libraries (lib_symbol_mismatch), the footprint libraries of every Footprint
field (footprint_link_issues) and the models of every Sim.Library field (simulation_model_issue). A netlist comes from
the sheets alone: their symbols are embedded.

A .pretty or symbol library folder is bound as a whole: KiCad 10 loads all of it, and one malformed neighbour makes
every footprint of the library unavailable. A global table is bound by the rows in use, so an unrelated global library
changes nothing.
What kai must not or cannot read (UNC paths, links, plugin libraries, foreign variables) is listed under `unbound`: it
is reported as reduced coverage, never taken as unchanged evidence and never opened.
Every manifest also binds the KiCad installed now (kicad_identity), not the one the run was created with.
"""
from __future__ import annotations

import collections
import functools
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath

from .core import KICAD_CLI, inside_unlinked, is_link, path_hazard, read_json, sha256_file
from .run import Run, _sheet_refs

SCHEMA = "kai.check-inputs/2"
BINDING_SCHEMA = "kai.check-binding/1"
OPERATIONS = ("drc", "erc", "netlist")

_STR = r'"((?:[^"\\]|\\.)*)"'
_BOARD_FOOTPRINT = re.compile(r"\(footprint\s+" + _STR)
_LIB_ID = re.compile(r"\(lib_id\s+" + _STR)
# the Footprint field, and the Footprint of a design variant: (field (name "Footprint") (value "..."))
_FOOTPRINT_FIELD = re.compile(r'"Footprint"\s*\)?\s*(?:\(value\s+)?' + _STR)
_SIM_LIBRARY = re.compile(r'"Sim\.Library"\s*\)?\s*(?:\(value\s+)?' + _STR)
_SIM_INCLUDE = re.compile(r"(?im)^\s*\.(?:inc|include|lib)\s+\S")


@functools.lru_cache(maxsize=16384)
def _library_file_sha256(path: str, _identity: tuple) -> str:
    return sha256_file(Path(path))


def _library_sha256(path: Path) -> str:
    """SHA-256 of a library file, hashed once per process while its size, times and file id stay the same."""
    st = os.stat(path)
    return _library_file_sha256(str(path), (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino))


def kicad_identity() -> str | None:
    """SHA-256 of the installed kicad-cli, whose version resource changes with every KiCad build; None without one.
    The file is read, never started: `kai status` asks for this too."""
    return _library_sha256(KICAD_CLI) if KICAD_CLI.is_file() else None


def read_record(path: Path):
    """A record kai derives itself; None when it is missing or damaged: it then proves nothing and is made again."""
    try:
        return read_json(path)
    except (ValueError, RecursionError):
        return None


def library_items(texts, *patterns) -> collections.Counter:
    """How often each (library nickname, item name) stands where a pattern looks."""
    found = collections.Counter()
    for text in texts:
        for rx in patterns:
            for raw in rx.findall(text):
                nick, sep, name = raw.replace('\\"', '"').replace("\\\\", "\\").partition(":")
                if sep and nick:
                    found[nick, name] += 1
    return found


def _nicknames(texts, *patterns) -> set:
    return {nick for nick, _ in library_items(texts, *patterns)}


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def manifest(run: Run, operation: str, tree: Path, *, pcb: Path | None = None) -> dict:
    """The inputs of `operation` on the project copy in the run tree `tree` (work/ layout).

    pcb: the board judged when it is not the tree's own; it is recorded under the tree board's name.
    `files` maps a path (relative to the tree when inside it) to its SHA-256, or None when it is missing.
    """
    if operation not in OPERATIONS:
        raise ValueError(f"unknown check operation: {operation}")
    name, rel = run.meta["project_name"], run.meta["project_rel_dir"]
    proj = tree / rel
    pro, sch, own_pcb = (proj / f"{name}.kicad_{x}" for x in ("pro", "sch", "pcb"))
    out = {"schema": SCHEMA, "operation": operation, "kicad_cli": kicad_identity(), "files": {},
           "libraries": {}, "unbound": []}

    def label(p: Path) -> str:
        a, root = os.path.abspath(p), os.path.abspath(tree)
        inside_tree = os.path.normcase(a).startswith(os.path.normcase(root) + os.sep)
        return Path(os.path.relpath(a, root)).as_posix() if inside_tree else a

    def unbound(what: str, reason: str) -> None:
        if {"input": what, "reason": reason} not in out["unbound"]:
            out["unbound"].append({"input": what, "reason": reason})

    def add(p: Path, source: Path | None = None) -> None:
        source = p if source is None else source
        if hazard := path_hazard(str(source)):
            unbound(str(source), f"{hazard}: not touched")
        else:
            out["files"][label(p)] = sha256_file(source) if source.is_file() else None

    sheets = [sch, *_sheet_refs(proj, sch, set())]
    if operation != "drc":  # every sheet file of the project folder, referenced or not
        sheets += sorted(proj.rglob("*.kicad_sch"))
    sheets = list(dict.fromkeys(Path(os.path.abspath(s)) if not path_hazard(str(s)) else s for s in sheets))
    add(pro)
    for s in sheets:
        add(s)
    if operation == "drc":
        add(own_pcb, pcb)
        add(pro.with_suffix(".kicad_dru"))
    if operation != "netlist":
        _bind_libraries(out, operation, proj, pro, pcb or own_pcb, sheets, add, label, unbound)
    out["unbound"].sort(key=lambda e: (e["input"], e["reason"]))
    return out


def _bind_libraries(out, operation, proj, pro, pcb, sheets, add, label, unbound) -> None:
    from .library import FootprintResolver  # library imports project, which this module's callers import
    texts = [_text(s) for s in sheets if not path_hazard(str(s))]
    kinds = {"fp": _nicknames([_text(pcb)], _BOARD_FOOTPRINT) if operation == "drc"
             else _nicknames(texts, _FOOTPRINT_FIELD)}
    if operation == "erc":
        kinds["sym"] = _nicknames(texts, _LIB_ID)
    settings, data = (pro if pro.is_file() else None), {}
    try:
        data = read_json(pro) if settings else {}
    except (OSError, ValueError, RecursionError):  # KiCad may still read it (a byte order mark, for one)
        settings = None
        unbound("project settings", "not readable JSON: the variables and the drawing sheet it names are unknown")
    for kind, nicks in kinds.items():
        add(proj / f"{kind}-lib-table")
        resolver = FootprintResolver(proj, settings, table_name=f"{kind}-lib-table")
        for t in resolver.tables:  # tables nested in the project's; a global one is bound by the rows in use
            if t["table"].startswith("project table") and not t.get("error"):
                add(Path(t["path"]))
        if kind == "fp":
            _bind_drawing_sheet(operation, proj, data, resolver, add, unbound)
        elif operation == "erc":
            _bind_simulation_models(texts, proj, resolver, add, unbound)
        for nick in sorted(nicks):
            out["libraries"][f"{kind}:{nick}"] = _library(kind, nick, resolver, label, unbound)


def partial_tables(resolver) -> bool:
    return any(t.get("error") or t.get("nested_tables_not_read") for t in resolver.tables)


def library_row(nick: str, resolver) -> tuple[dict | None, str | None]:
    """(the table row a nickname names, why kai cannot tell or read which library that is; None when it can)."""
    row = resolver.project_rows.get(nick) or resolver.global_rows.get(nick)
    if row is None:
        return None, "not found, and a library table could not be read completely" if partial_tables(resolver) else None
    if row["type"] != "KiCad":
        return row, f"a {row['type']} library (kai reads KiCad libraries only)"
    if row["foreign"]:
        return row, resolver._not_expanded(row["foreign"])
    if row["missing"]:
        return row, f"undefined variable(s) {', '.join(row['missing'])}"
    if row["hazard"]:
        return row, f"{row['hazard']}: not touched"
    ok, why = resolver.check_file(row["path"])
    return row, why if ok is None else None


def _library(kind: str, nick: str, resolver, label, unbound) -> dict:
    what = f"{kind}:{nick}"
    row, problem = library_row(nick, resolver)
    if problem:
        unbound(what, problem)
    if row is None:
        return {"source": "absent"}
    rec = {"source": "project" if nick in resolver.project_rows else "global", "type": row["type"],
           "uri": row["uri"], "sha256": None}
    if row["type"] == "KiCad" and (path := row["path"]) is not None:
        rec["path"] = label(path)
        if problem:
            return rec
        if kind == "sym" and path.is_file():
            rec["sha256"] = _library_sha256(path)
        elif path.is_dir():  # footprints always; a symbol library may be a folder of symbol files
            suffix = ".kicad_sym" if kind == "sym" else ".kicad_mod"
            files = sorted((p for p in path.iterdir() if p.name.lower().endswith(suffix)), key=lambda p: p.name)
            if linked := [p.name for p in files if is_link(p)]:
                unbound(what, f"library file(s) reached through a link: {', '.join(linked[:3])}")
            else:
                h = hashlib.sha256()
                for p in files:
                    h.update(f"{p.name}\0{_library_sha256(p)}\n".encode())
                rec["sha256"] = h.hexdigest()
    return rec


def _bind_drawing_sheet(operation, proj, settings, resolver, add, unbound) -> None:
    """The drawing sheet named by the project file (board and schematic have their own setting)."""
    section = settings.get("pcbnew" if operation == "drc" else "schematic") if isinstance(settings, dict) else None
    uri = section.get("page_layout_descr_file") if isinstance(section, dict) else None
    if not isinstance(uri, str) or not uri or uri.startswith("kicad-embed://"):  # an embedded one is hashed already
        return
    _bind_file("drawing sheet", uri, proj, resolver, add, unbound)


def _bind_file(what, uri, proj, resolver, add, unbound) -> Path | None:
    """Add the file a project setting or field names, relative to the project folder; its path when it was added."""
    expanded, _, _ = resolver.expand(uri, proj)
    if expanded is None:
        return unbound(what, f"{uri} uses a variable kai does not expand")
    if hazard := path_hazard(expanded):
        return unbound(what, f"{hazard}: not touched")
    path = Path(expanded) if Path(expanded).is_absolute() else proj / expanded
    if not inside_unlinked(path, Path(path.anchor)):
        return unbound(what, "reached through a link or junction: not followed")
    add(path)
    return path


def _bind_simulation_models(texts, proj, resolver, add, unbound) -> None:
    """The model files of the Sim.Library fields. KiCad also searches folders of its own and follows includes."""
    fields = [raw for t in texts for raw in _SIM_LIBRARY.findall(t)]
    for uri in sorted({raw.replace('\\"', '"').replace("\\\\", "\\") for raw in fields}):
        if not uri or uri.startswith("kicad-embed://"):  # an embedded one is hashed with its sheet
            continue
        what = f"simulation model {uri}"
        path = _bind_file(what, uri, proj, resolver, add, unbound)
        if path is None:
            continue
        if not path.is_file():
            unbound(what, "not in the project folder; KiCad may find it elsewhere")
        elif _SIM_INCLUDE.search(_text(path)):
            unbound(what, "includes other files, which kai does not follow")


def digest(m: dict) -> str:
    return hashlib.sha256(json.dumps(m, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode("utf-8", "surrogatepass")).hexdigest()


def key(m: dict, salt: str) -> str:
    """Cache key of a check result: its inputs and what kai did with them (`salt`: command and layout version)."""
    return hashlib.sha256(f"{digest(m)}\0{salt}".encode()).hexdigest()


def erc_key(m: dict, name: str) -> str:
    """Cache key of an ERC result. v2: the strict copy also raises the checks KiCad ignores by default."""
    return key(m, name + ":v2" if name.endswith("-strict") else name)


def run_manifest(run: Run, operation: str, target: str = "work") -> dict:
    return manifest(run, operation, run.tree(target))


def external_libraries(run: Run) -> dict:
    """{library: {path, sha256}} of the libraries work's DRC and ERC read from outside the run copy."""
    return {name: {"path": rec["path"], "sha256": rec["sha256"]}
            for operation in ("drc", "erc") for name, rec in run_manifest(run, operation)["libraries"].items()
            if os.path.isabs(rec.get("path", ""))}


def same_inputs(a: dict, b: dict) -> bool:
    """Whether two trees' manifests prove equal inputs. What could not be read proves nothing, unless both name the
    same place outside the trees."""
    if a["files"] != b["files"] or a["libraries"] != b["libraries"] or a["unbound"] != b["unbound"]:
        return False
    for e in a["unbound"]:
        uri = (a["libraries"].get(e["input"]) or {}).get("uri")
        if uri is None or "KIPRJMOD" in uri:
            return False
    return True


_CLASSES = {".kicad_pro": "project_settings", ".kicad_dru": "custom_rules", ".kicad_sch": "schematic",
            ".kicad_wks": "drawing_sheet", ".kicad_pcb": "board", ".kicad_sym": "library_content",
            ".kicad_mod": "library_content"}


def input_class(name: str) -> str:
    """The role of a project file by its name. `probably_derived` (PDF, CSV, BOM) is a label for the reader, not a
    proof that no check reads the file."""
    p = PurePosixPath(name.replace("\\", "/").lower())
    if p.name in ("fp-lib-table", "sym-lib-table"):
        return "library_table"
    if any(part.endswith(".pretty") for part in p.parts):
        return "library_content"
    if p.suffix in (".pdf", ".csv") or re.search(r"(?<![a-z])bom(?![a-z])", p.stem):
        return "probably_derived"
    return _CLASSES.get(p.suffix, "unclassified")


def differences(a: dict, b: dict) -> list[dict]:
    """[{input, class, before, after}] of the files (SHA-256) and libraries (class `library`, whole record) in which
    two manifests of one operation differ; None on the side that lacks it. `unbound` inputs are not covered."""
    return [{"input": name, "class": input_class(name) if part == "files" else "library",
             "before": a[part].get(name), "after": b[part].get(name)}
            for part in ("files", "libraries") for name in sorted(a[part].keys() | b[part].keys())
            if a[part].get(name) != b[part].get(name) or (name in a[part]) != (name in b[part])]


def binding(m: dict, reports: Path, names: list[str]) -> dict:
    """The record that ties finished result files to the inputs they describe; written last by the caller."""
    return {"schema": BINDING_SCHEMA, "inputs_sha256": digest(m), "inputs": m,
            "files": {n: sha256_file(reports / n) for n in names}}


def binding_current(record, m: dict, reports: Path, names: list[str]) -> bool:
    """Whether `record` binds exactly `names`, unchanged, to the inputs `m`."""
    if not isinstance(record, dict) or record.get("schema") != BINDING_SCHEMA or record.get("inputs_sha256") != digest(m):
        return False
    files = record.get("files")
    return (isinstance(files, dict) and set(files) == set(names)
            and all((reports / n).is_file() and files[n] == sha256_file(reports / n) for n in names))
