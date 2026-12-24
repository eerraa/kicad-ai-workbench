"""What a change of source files reaches: the projects that use a changed library item and the runs that copied a
changed file. Everything is found by the canonical path of the changed source file, never by a library's name.

Read-only and informational: no lock is taken, nothing is written and no result approves or refuses anything. Item use
is read from the saved files as text; it says where a changed definition is used, not what the change does there. What
cannot be read is listed under `unchecked` and makes the preview incomplete, never clean.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import check_inputs, core, library, project, source_apply
from .lifecycle import _real_child, holds_lock, read_lock
from .run import Run, _iter_tree, _sheet_refs

SCHEMA = "kai.impact/1"
OLDEST_FORMAT = 20211014  # KiCad 6: from here on library names are quoted and readable by these patterns
_MODEL = re.compile(r"\(model\s+" + check_inputs._STR)
_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


def canonical(path) -> str:
    return os.path.normcase(os.path.realpath(path))


# --------------------------------------------------------------------------
# other runs
# --------------------------------------------------------------------------

def open_run(path: Path) -> Run:
    """Another run, for reading only. ValueError when kai refuses it or it may change while it is read."""
    lock = read_lock(path)
    if lock and lock.get("live") and not holds_lock(path):
        raise ValueError(f"unstable: locked by `{lock.get('command', 'another kai process')}`")
    previous = core._active_run
    try:
        run = Run(path)
    except SystemExit:
        raise ValueError("kai refuses this run folder (kai status names the reason)") from None
    finally:
        core.set_active_run(previous)
    if run.meta.get("closing"):
        raise ValueError("unstable: an interrupted close is pending")
    return run


def covering_runs(run: Run, paths) -> tuple[list[tuple[Run, dict]], list[dict]]:
    """([(other run, {source path: its path relative to that run's source root})], runs that could not be read) for
    the runs whose copied source folders hold any of `paths`."""
    hits, unread = [], []
    for folder in sorted(run.path.parent.iterdir()):
        if folder == run.path or not _real_child(folder) or not (folder / "run.json").exists():
            continue  # without run.json it is no run: every command refuses it
        try:
            meta = core.read_json(folder / "run.json")
            if problem := project.source_root_problem(meta):
                raise ValueError(problem)
            root = os.path.realpath(meta["source_root"])
            scope = [canonical(os.path.join(root, d)) for d in meta["copied_dirs"]]
            rels = {}
            for path in paths:
                key = canonical(path)
                if any(key == d or key.startswith(d + os.sep) for d in scope):
                    rels[path] = Path(os.path.relpath(os.path.realpath(path), root)).as_posix()
            if rels:
                hits.append((open_run(folder), rels))
        except _ERRORS as exc:
            unread.append({"input": f"run {folder.name}", "reason": str(exc)})
    return hits, unread


def _run_states(run: Run, changes: list[dict]) -> tuple[list[dict], list[dict]]:
    from .rules import load_rules_baseline
    hits, unread = covering_runs(run, [c["path"] for c in changes])
    out = []
    for other, rels in hits:
        try:
            manifest, problems = project._manifest(other)
            if problems:
                raise ValueError("; ".join(problems))
            baseline = load_rules_baseline(other)
            manifest.update(baseline["refreshed_rels"] if baseline else {})
            names = {os.path.normcase(rel): rel for rel in manifest}
            approved, _ = source_apply.approved_records(other)
            listed = {os.path.normcase(p) for p in (core.read_json(other.path / project.SOURCE_LISTING) or {})
                      .get("paths", [])}
            files = []
            for c in changes:
                if c["path"] not in rels:
                    continue
                rel = names.get(os.path.normcase(rels[c["path"]]), rels[c["path"]])
                if rel not in manifest and rel not in approved and os.path.normcase(rel) in listed:
                    continue  # there at init but not copied (a 3D model): that run does not check it
                work = source_apply._hash(other.tree() / rel)
                accepted = {manifest.get(rel), *(r["sha256"] for r in approved.get(rel, []))}
                files.append({"path": c["path"],
                              "work_relation": "same" if work == c["after_sha256"] else
                                               "old" if work == c["before_sha256"] else "third",
                              "already_drifted": c["before_sha256"] not in accepted,
                              "will_refuse_after_publication": c["after_sha256"] not in accepted})
            open_run(other.path)  # still neither locked nor closing: the states above describe one moment
            if files:
                out.append({"run": other.path.name, "kind": other.kind, "files": files})
        except _ERRORS as exc:
            unread.append({"input": f"run {other.path.name}", "reason": str(exc)})
    return out, unread


def external_applies(run: Run, drifted: dict) -> tuple[list[dict], list[dict], list[dict]]:
    """Which other run's publication put the bytes now at a drifted source path {path: (rel, sha256)} there:
    (validated native records, records of closed runs, which cannot be validated in the archive, runs that could not
    be read). Only the last publication of a path since this run was copied explains it: bytes of an earlier one were
    put back by hand."""
    found, archived, last = [], [], {}
    hits, unread = covering_runs(run, list(drifted))
    for other, rels in [(run, drifted), *hits]:
        try:
            records, _ = source_apply._approved_records_meta(other)
            for item in (item for items in records.values() for item in items if item["native"]):
                for path in rels:
                    if canonical(item["public"]["path"]) == canonical(path) and (
                            path not in last or item["order"] > last[path][1]["order"]):
                        last[path] = other, item
        except _ERRORS as exc:
            unread.append({"input": f"run {other.path.name}", "reason": str(exc)})
    created, manifest = run.meta.get("created") or "", project._manifest(run)[0]
    for path, (other, item) in last.items():
        rel, sha = drifted[path]
        # A publication while the source was being copied is older than `created`, but starts from the copied bytes.
        since = item["order"][0] >= created or item["before_sha256"] == manifest.get(rel)
        if other is not run and item["sha256"] == sha and since:
            found.append({"path": path, "sha256": sha, "run": other.path.name, "record": item["record"],
                          "record_sha256": core.sha256_file(Path(item["record"])),
                          "work_matches_source": source_apply._hash(run.tree() / rel) == sha})
    left = {canonical(p): p for p in drifted if p not in {e["path"] for e in found}}
    closed = {path: (item["order"], None, "", "") for path, (_, item) in last.items()}
    archive = run.path.parent.parent / "archive"
    for path in sorted(archive.glob("*/kept/scratch/source-apply/*/record.json")) if left else []:
        try:
            record = core.read_json(source_apply.safe_path(path))
            order = str(record.get("completed_at") or record.get("at")), path.stat().st_mtime_ns
            for e in record["files"] if record.get("status") == "applied" else []:
                here = left.get(canonical(e["destination"]))
                if here is not None and (here not in closed or order > closed[here][0]):
                    closed[here] = order, e, Path(record["run"]).name, str(path)
        except _ERRORS:
            continue
    for path, (order, e, name, record) in closed.items():
        rel, sha = drifted[path]
        if e and e.get("after_sha256") == sha and (order[0] >= created or e.get("before_sha256") == manifest.get(rel)):
            archived.append({"path": path, "sha256": sha, "run": name, "record": record})
    return found, archived, unread


# --------------------------------------------------------------------------
# the change
# --------------------------------------------------------------------------

def design_files(run: Run) -> list[str]:
    """Work files in the copied source folders, without KiCad's local state and kai's own datasheet copies."""
    manifest, work, out = project._manifest(run)[0], run.tree(), []
    sheets = f"{run.meta['project_rel_dir']}/datasheets/" if run.kind == "project" else None
    for d in run.meta["copied_dirs"]:
        for p in _iter_tree(work / d):
            rel = p.relative_to(work).as_posix()
            local = p.name.endswith(project._WATCH_SKIP_SUFFIX) or (sheets and rel.startswith(sheets))
            if rel in manifest or not local:
                out.append(rel)
    return sorted(set(out))


def unpublished_work(run: Run) -> list[str]:
    """Work files that are neither the copied source, nor published by this run, nor what the source holds now."""
    manifest, root = project._manifest(run)[0], Path(run.meta["source_root"])
    approved, _ = source_apply.approved_records(run)
    out = []
    for rel in sorted({*design_files(run), *manifest}):
        work = source_apply._hash(run.tree() / rel)
        if work not in (manifest.get(rel), source_apply._hash(root / rel),
                        *(r["sha256"] for r in approved.get(rel, []))):
            out.append(rel)
    return out


def _changes(run: Run, names) -> tuple[list[dict], list[dict]]:
    root, work, unread, changes = Path(run.meta["source_root"]), run.tree(), [], []
    rels = dict.fromkeys(source_apply.work_file(run, n)[1] for n in names) if names else design_files(run)
    for rel in rels:
        try:
            before, after = source_apply._hash(root / rel), source_apply._hash(work / rel)
        except (OSError, ValueError) as exc:
            unread.append({"input": rel, "reason": str(exc)})
            continue
        if after is None:
            raise ValueError(f"not a work file: {rel}")
        if before != after:
            changes.append({"path": str(root / rel), "rel": rel, "before_sha256": before, "after_sha256": after})
        elif names:
            raise ValueError(f"no change to preview: {root / rel}")
    if not names:
        gone = [rel for rel in project._manifest(run)[0]
                if not (work / rel).exists() and (root / rel).exists()]
        unread += [{"input": rel, "reason": "removed in work/: source-apply deletes nothing, not previewed"}
                   for rel in sorted(gone)]
    return changes, unread


def _items(run: Run, changes: list[dict]) -> tuple[dict, dict, list[dict]]:
    """({(kind, library path): {"path", "items": {name: change}, or None when unknown}}, {model path: path},
    what could not be compared). Adds `items` to each changed library file."""
    root, rels = Path(run.meta["source_root"]), [c["rel"] for c in changes]
    work, source = library.libraries(run.tree(), rels), library.libraries(root, rels)
    diff = library.changes(work, source)
    libs, models, unread, by_rel = {}, {}, [], {}
    for kind, entries in (("sym", diff["symbols"]), ("fp", diff["footprints"])):
        for e in entries:
            rel, items = e["library"], None
            if "note" in e:
                unread.append({"input": rel, "reason": "symbols could not be parsed: every use is undetermined"})
            else:
                items = {n: how for how in ("added", "removed", "changed") for n in e[how]}
                if kind == "sym" and rel in work["sym"]:
                    forms = library.read_symbol_lib(work["sym"][rel])["symbols"]
                    parents = library._parents(forms)
                    for name in forms:  # a derived symbol changes with the symbol it extends
                        chain = [name, *library._ancestors(name, parents, forms)]
                        if {parents.get(n) for n in chain} & set(items):  # also a parent that was removed
                            items.setdefault(name, "parent_changed")
            libs[kind, canonical(root / rel)] = {"path": str(root / rel), "items": items}
            by_rel[rel] = items
    for c in changes:
        rel = Path(c["rel"])
        if c["rel"] in by_rel:
            c["items"] = by_rel[c["rel"]]
        elif (lib := by_rel.get(rel.parent.as_posix())) is not None and rel.suffix.lower() == ".kicad_mod":
            c["items"] = {rel.stem: lib[rel.stem]}
        elif rel.name in library.TABLES:
            unread.append({"input": c["rel"], "reason": "library table changed: its effect on nicknames is not "
                                                        "previewed"})
        elif rel.name.lower().endswith(library.MODEL_SUFFIXES):
            models[canonical(c["path"])] = c["path"]
        elif rel.suffix.lower().startswith(".kicad_") and not (
                run.kind == "project" and rel.is_relative_to(run.meta["project_rel_dir"])):
            unread.append({"input": c["rel"], "reason": "shared file that is no library: the projects that use it "
                                                        "are not searched"})
    return libs, models, unread


# --------------------------------------------------------------------------
# consumer projects
# --------------------------------------------------------------------------

def _read_design(pro: Path) -> tuple[list[str], str, list[dict]]:
    """(texts of the schematic files, text of the board, files that could not be read) of a project."""
    unread, sheets, board = [], [], ""

    def read(p: Path) -> str:
        try:
            if hazard := core.path_hazard(str(p)):
                raise ValueError(f"{hazard}: not touched")
            version = project.format_version(p)
            if version is None or version < OLDEST_FORMAT:
                raise ValueError("no KiCad 6 or later file header: its library names were not read")
            return p.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            unread.append({"input": str(p), "reason": str(exc)})
            return ""

    sch, pcb = pro.with_suffix(".kicad_sch"), pro.with_suffix(".kicad_pcb")
    if sch.exists():
        sheets = [read(p) for p in dict.fromkeys([sch, *_sheet_refs(pro.parent, sch, set())])]
    if pcb.exists():
        board = read(pcb)
    if not sch.exists() and not pcb.exists():
        unread.append({"input": str(pro), "reason": "no schematic or board beside the project file"})
    return sheets, board, unread


def _consumer(pro: Path, libs: dict, models: dict) -> tuple[dict, list[dict]]:
    sheets, board, unread = _read_design(pro)
    # The symbols cached in (lib_symbols ...) come first and carry fields of their own: count placed symbols only.
    placed = [t[t.find("(lib_id"):] for t in sheets if "(lib_id" in t]
    scans = [("sym", "sch", check_inputs.library_items(sheets, check_inputs._LIB_ID)),
             ("fp", "sch", check_inputs.library_items(placed, check_inputs._FOOTPRINT_FIELD)),
             ("fp", "pcb", check_inputs.library_items([board], check_inputs._BOARD_FOOTPRINT))]
    resolvers = {k: library.FootprintResolver(pro.parent, pro, table_name=f"{k}-lib-table") for k in ("sym", "fp")}
    uses, unresolved = [], {}
    for kind, where, items in scans:
        for (nick, name), count in sorted(items.items()):
            row, problem = check_inputs.library_row(nick, resolvers[kind])
            if row is None or problem:
                unresolved[kind, nick] = problem or "in neither the project's nor the global library table"
                if problem:
                    unread.append({"input": f"{pro}: {kind}:{nick}", "reason": problem})
                continue
            lib = libs.get((kind, canonical(row["path"])))
            change = lib and ("undetermined" if lib["items"] is None else lib["items"].get(name))
            if change:
                uses.append({"library": lib["path"], "nickname": nick, "item": name, "change": change,
                             "where": where, "count": count})
    for raw in _MODEL.findall(board) if models else []:
        raw = library._unescape(raw).strip()
        if raw.startswith("kicad-embed://"):
            continue
        path = resolvers["fp"].model_path(raw, set())
        if isinstance(path, dict):  # the verdict on a reference without a file to compare
            unread.append({"input": f"{pro}: model {raw}", "reason": path["reason"]})
        elif canonical(path) in models:
            use = {"model": models[canonical(path)], "where": "pcb"}
            hit = next((u for u in uses if u.get("model") == use["model"]), None)
            if hit is None:
                uses.append(hit := {**use, "count": 0})
            hit["count"] += 1
    unread = list({(e["input"], e["reason"]): e for e in unread}.values())
    return {"project": str(pro), "uses": uses,
            "unresolved_nicknames": [{"kind": k, "nickname": n, "reason": why}
                                     for (k, n), why in sorted(unresolved.items())]}, unread


def _projects(run: Run, libs: dict, models: dict, explicit) -> tuple[str | None, list[dict], list[dict]]:
    # A library run looks where libcheck looks; a project run copies shared folders from below its allowed root.
    root = Path(run.meta["source_root"]).parent if run.kind == "library" else Path(
        run.meta.get("allowed_root") or run.meta["source_root"])
    unread, out = [], []
    if core.path_hazard(str(root)) or root.parent == root:
        unread.append({"input": str(root), "reason": "not searched for consumers: name them with --project"})
        found, root = [], None
    else:
        found = library.projects_below(root, skipped := [])
        unread += [{"input": str(p), "reason": "link or junction: not searched for consumers"} for p in skipped]
    report = core.read_json(run.reports / "library-impact.json", {})
    current = (run.kind == "library" and bool(report) and report.get("complete") is True
               and report.get("work_digest") == library.work_digest(run))
    compared = {p.get("project") for p in report.get("projects", [])} if current else set()
    for pro in sorted({p.resolve() for p in (*found, *map(library.named_project, explicit))}):
        try:
            row, problems = _consumer(pro, libs, models)
        except _ERRORS as exc:
            row, problems = {"project": str(pro), "uses": None}, [{"input": str(pro), "reason": str(exc)}]
        row["erc"] = str(run.reports / "library-impact.json") if str(pro) in compared else "not_run"
        out.append(row)
        unread += problems
    return str(root) if root else None, out, unread


def preview(run: Run, names=(), explicit=()) -> dict:
    """The kai.impact/1 record of publishing `names` (work files; default: every changed one)."""
    if problem := project.source_root_problem(run.meta):
        raise ValueError(problem)
    changes, unchecked = _changes(run, names)
    libs, models, unread = _items(run, changes)
    unchecked += unread
    root, projects = None, []
    if libs or models:
        root, projects, unread = _projects(run, libs, models, [*run.meta.get("library_projects", []), *explicit])
        unchecked += unread
    runs, unread = _run_states(run, changes)
    unchecked += unread
    return {"schema": SCHEMA, "run": run.path.name, "changes": changes, "consumer_search_root": root,
            "projects": projects, "runs": runs, "unchecked": unchecked, "complete": not unchecked,
            "note": "informational: approves nothing and changes no verdict; counts are occurrences in saved files, "
                    "not an electrical or mechanical assessment"}


def cmd_impact(a) -> int:
    try:
        result = preview(Run.resolve(a.run), a.files, a.project)
    except (OSError, ValueError) as exc:
        core.print_json({"schema": SCHEMA, "complete": False, "error": str(exc)})
        return 2
    core.print_json(result)
    return 0 if result["complete"] else 1
