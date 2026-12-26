"""Run creation and source checks: init, verify-source, profile command, tool versions, report cache."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .core import (
    ARCHIVE, DATA_ROOT, FREEROUTING_JAR, HAPPY, JAVA, KCT, KICAD_CLI, LOCK, RUNS, WORKBENCH, die, entry_problem, inside,
    inside_unlinked,
    is_link, now, path_hazard, print_json, read_json, remove_file, run_cmd, set_active_run, sha256_file, write_json,
)
from .run import Run, _copy_tree, _lib_table_refs, _make_read_only, _plain_rel, _sheet_refs, _walk, kind_errors
from .profiles import apply_profile, check_profile, match_profile, profile_notes_warnings, style_info


def tool_versions() -> dict:
    v = {}
    rc, out, _, _ = run_cmd([KICAD_CLI, "version"], timeout=60) if KICAD_CLI.is_file() else (1, "", "", 0.0)
    v["kicad_cli"] = out.strip() if rc == 0 else None
    if KCT.is_file():
        rc, out, _, _ = run_cmd([KCT, "--version"], timeout=60)
        v["kicad_tools"] = out.strip() if rc == 0 else None
    else:
        v["kicad_tools"] = None
    m = re.search(r"freerouting-([\d.]+)\.jar", FREEROUTING_JAR.name)
    v["freerouting"] = f"{m.group(1)} (jar)" if m and FREEROUTING_JAR.exists() else None
    if Path(JAVA).is_file():
        rc, out, err, _ = run_cmd([JAVA, "-version"], timeout=60)
        v["java"] = (err or out).splitlines()[0] if rc == 0 else None
    else:
        v["java"] = None
    if (HAPPY / ".git").exists():
        rc, out, _, _ = run_cmd(["git", "-C", HAPPY, "log", "-1", "--format=%h %s"], timeout=60)
        v["kicad_happy"] = out.strip()[:80] if rc == 0 else None
    else:
        pin = LOCK.get("kicad_happy", {})
        marker = HAPPY / "lock-sha256.txt"
        v["kicad_happy"] = None
        if marker.is_file() and not entry_problem(marker) and marker.read_bytes() == pin.get("sha256", "").encode():
            v["kicad_happy"] = pin.get("commit")
    return v


def cmd_profile(a) -> int:
    run = Run.resolve(a.run)
    name = a.set or match_profile(run.meta.get("project_name") or run.meta.get("library_name") or "")
    apply_profile(run.path, run.meta, name)
    run.save()
    run.journal("profile", name=name)
    warnings = profile_notes_warnings(run.path)
    warn(warnings)
    print_json({"profile": run.meta["profile"], "notes": str(run.path / "profile-notes.md"), "warnings": warnings})
    return 0


def _git(path: Path) -> list:
    # A query must not write into the user's repository: without --no-optional-locks `git status`
    # refreshes .git/index, and an fsmonitor hook would start a daemon there.
    return ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", path]


def _git_toplevel(path: Path) -> Path | None:
    rc, top, _, _ = run_cmd(_git(path) + ["rev-parse", "--show-toplevel"], timeout=60)
    return Path(top.strip()).resolve() if rc == 0 and top.strip() else None


def source_git_state(path: Path) -> dict | None:
    """Commit/branch/dirty state of the source project, so a run names what it verified."""
    git = _git(path)
    rc, top, _, _ = run_cmd(git + ["rev-parse", "--show-toplevel"], timeout=60)
    if rc != 0:
        return None
    _, head, _, _ = run_cmd(git + ["rev-parse", "HEAD"], timeout=60)
    _, branch, _, _ = run_cmd(git + ["branch", "--show-current"], timeout=60)
    _, dirty, _, _ = run_cmd(git + ["status", "--porcelain", "--", "."], timeout=60)
    return {"repo": top.strip(), "commit": head.strip(), "branch": branch.strip(),
            "uncommitted_changes_in_project": bool(dirty.strip())}


SOURCE_LISTING = "source-listing.json"
# Not reported as `added`: what KiCad itself writes next to a project, plus its
# local history (.history) and git's own store.
_WATCH_SKIP_DIRS = (".git", ".history")
_WATCH_SKIP_SUFFIX = (".kicad_prl", "fp-info-cache", ".lck")
_WATCH_SKIP_PREFIX = ("_autosave-", "~")


def source_listing(root: Path, dirs: list[str], known: set | None = None) -> list[str]:
    """Relative paths (directories end in '/') under the copied source dirs, minus KiCad's own artifacts.

    With `known`, a directory absent from it is listed once, without walking its contents.
    """
    out = []
    for d in dirs:
        for cur, subdirs, files in os.walk(root / d):
            rel = Path(cur).relative_to(root).as_posix()
            keep = []
            for s in sorted(subdirs):
                if s.endswith("-backups") or s in _WATCH_SKIP_DIRS:
                    continue
                out.append(f"{rel}/{s}/")
                if (known is None or f"{rel}/{s}/" in known) and not is_link(Path(cur) / s):  # links: listed only
                    keep.append(s)
            subdirs[:] = keep
            out += [f"{rel}/{f}" for f in sorted(files)
                    if not f.endswith(_WATCH_SKIP_SUFFIX) and not f.startswith(_WATCH_SKIP_PREFIX)]
    return out


def _norm(p) -> str:
    return os.path.normcase(os.path.realpath(p)).rstrip("\\/")


def _below(child: str, parent: str) -> bool:
    return child.startswith(parent + os.sep)


def _forms(p) -> list[str]:
    """`p` as given (absolute, not resolved) and after resolving links and junctions, normalised for comparing:
    a path below a junction is judged by where it is named as well as by where it leads."""
    return list(dict.fromkeys([os.path.normcase(os.path.abspath(p)).rstrip("\\/"), _norm(p)]))


def _guarded() -> dict:
    return {"the workbench": WORKBENCH, "the data root": DATA_ROOT, "runs/": RUNS, "archive/": ARCHIVE}


def _inside_guarded(forms: list[str]) -> tuple[str, Path] | None:
    """(label, folder) of the workbench, data root or runs/ that a form of the path is or lies in; a form inside
    archive/ (where a closed result may seed a new run) or bundled read-only examples/ is not counted."""
    guarded, archive = _guarded(), _forms(ARCHIVE)
    examples = _forms(WORKBENCH / "examples")
    for f in forms:
        if any(_below(f, a) for a in archive) or any(_below(f, e) for e in examples):
            continue
        for label in ("runs/", "the workbench", "the data root"):
            if any(f == g or _below(f, g) for g in _forms(guarded[label])):
                return label, guarded[label]
    return None


def target_problem(path: Path, what: str = "target") -> str | None:
    """Why kai must not copy `path` into a run (None when it may): a UNC, device, drive-relative, root-relative or
    stream path (never touched); a link or junction itself; a folder holding the workbench, the data root, runs/
    or archive/ (a run would copy runs into itself); anything inside the workbench, the data root or runs/
    (another run's files, kai's own state), named there or reached there through a link, except inside
    archive/, where a closed result may seed a new run."""
    if hazard := path_hazard(str(path)):
        return f"{what} {path} is a {hazard}: kai does not touch it"
    a = Path(os.path.abspath(path))
    if os.path.lexists(a) and is_link(a):
        return f"{what} {path} is a link or junction: name the folder or file it points to"
    forms = _forms(a)
    for label, p in _guarded().items():
        if any(f == g or _below(g, f) for f in forms for g in _forms(p)):
            return f"{what} {path} holds {label} ({p}): kai does not copy its own folders into a run"
    if hit := _inside_guarded(forms):
        return (f"{what} {path} lies inside {hit[0]} ({hit[1]}): runs, kai state and workbench files are not run "
                "sources (a closed run's archive/ folder is)")
    return None


def check_target(path: Path, what: str = "target") -> None:
    """Refuse (exit 2) a run source kai must not copy (target_problem)."""
    if problem := target_problem(path, what):
        die(problem)


def source_root_problem(meta: dict) -> str | None:
    """Why the source root recorded in run.json must not be looked at (None when it may): not an absolute path;
    a UNC, device, drive-relative, root-relative or stream path (never touched); or, itself or a copied folder
    below it, inside the workbench, the data root or runs/ (archive/ aside), named there or reached through a
    link: a scratch copy there could stand in for the source and spoof verify-source."""
    s = meta.get("source_root") if isinstance(meta, dict) else None
    if not isinstance(s, str) or not s:
        return f"source_root is not a path: {s!r}"
    if hazard := path_hazard(s):
        return f"source_root {s} is a {hazard}: not touched"
    if not os.path.isabs(s):
        return f"source_root {s} is not an absolute path"
    dirs = meta.get("copied_dirs") if isinstance(meta.get("copied_dirs"), list) else []
    examples = _forms(WORKBENCH / "examples")
    s_forms = _forms(s)
    # Bundled examples/ may serve as a read-only source_root when every copied folder is a
    # plain subdirectory below examples/ (source-apply separately refuses writing into WORKBENCH).
    s_is_examples = (
        bool(dirs)
        and all(_plain_rel(d) for d in dirs)
        and all(f in examples for f in s_forms)
    )
    for idx, p in enumerate([s] + [os.path.join(s, d) for d in dirs if _plain_rel(d)]):
        if idx == 0 and s_is_examples:
            continue
        if hit := _inside_guarded(_forms(p)):
            return f"source_root {s} ({p}) lies inside {hit[0]} ({hit[1]}): not a source kai copied from"
    return None


def resolve_project(project: str) -> Path:
    """The .kicad_pro named by a file or by a folder holding exactly one."""
    check_target(Path(project), "project")
    src = Path(project).resolve()
    if src.is_dir():
        pros = list(src.glob("*.kicad_pro"))
        if len(pros) != 1:
            die(f"expected exactly one .kicad_pro in {src}, found {len(pros)}"
                + (" (and no KiCad library: *.kicad_sym or *.pretty, links not followed)" if not pros else ""))
        src = pros[0]
    if src.suffix != ".kicad_pro" or not src.exists():
        die(f"not a KiCad project file: {src}")
    check_target(src.parent, "project folder")  # the folder is what init copies
    return src


def cmd_init(a) -> int:
    from .library import init_library_run, library_target  # library builds on this module
    lib = library_target(a.project)
    if lib is not None:
        _run, summary = init_library_run(lib, a.name, a.profile, getattr(a, "with_3d", False))
    else:
        _run, summary = init_run(a.project, a.name, a.profile)
    print_json(summary)
    return 0


# --------------------------------------------------------------------------
# file format check: the source's KiCad file formats versus what the installed KiCad writes
# --------------------------------------------------------------------------

_FORMAT_HEADER = re.compile(rb"\A\s*\((kicad_pcb|kicad_sch)\s+\(version\s+(\d+)\s*\)")
FORMATS_NOT_RECORDED = ("this run was created before kai recorded file formats: the source's KiCad file format "
                        "was not compared with what the installed KiCad writes (`kai start --new` records it)")


def format_version(path: Path) -> int | None:
    """The `(version N)` of a .kicad_pcb/.kicad_sch header, else None."""
    with open(path, "rb") as fh:
        m = _FORMAT_HEADER.match(fh.read(4096))
    return int(m.group(2)) if m else None


def file_formats(run_dir: Path, rel_dir: str, name: str, kicad: str | None) -> dict:
    """Format versions of the source board and root schematic (their copies in original/) and of the files the
    installed KiCad writes: `kicad-cli <pcb|sch> upgrade --force` resaves a throwaway copy in scratch/ in its
    own format, which is then read back. A file without a version header is not given to KiCad."""
    out: dict = {"kicad": kicad}
    for kind in ("pcb", "sch"):
        rel = f"{rel_dir}/{name}.kicad_{kind}"
        src = run_dir / "original" / rel
        if not src.is_file():
            out[kind] = None
            continue
        rec = {"file": rel, "source": format_version(src), "installed": None}
        if rec["source"] is not None:
            copy = run_dir / "scratch" / "format-check" / kind / src.name  # KiCad writes .kicad_prl/locks beside it
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, copy)  # not copy2: original/ is read-only
            try:
                rc, so, se, _ = run_cmd([KICAD_CLI, kind, "upgrade", "--force", copy], timeout=300)
            except OSError as exc:
                rc, so, se = -1, "", str(exc)
            rec["installed"] = format_version(copy) if rc == 0 else None
            if rec["installed"] is None:
                rec["error"] = f"kicad-cli {kind} upgrade exited {rc}: {(se or so).strip()[:300]}"
        n, m = rec["source"], rec["installed"]
        rec["status"] = "unknown" if n is None or m is None else "older" if n < m else "newer" if n > m else "same"
        out[kind] = rec
    return out


def kicad_label(formats: dict) -> str:
    return f"KiCad {formats['kicad']}" if formats.get("kicad") else "the installed KiCad (version unknown)"


def format_warning(f: str, rec: dict, kicad: str,
                   saves: str = "kai accept/optimize/edit, or opening and saving it") -> str | None:
    """The warning for one file-format record ({source, installed, status, error?}) of file `f`, or None."""
    n, m, status = rec.get("source"), rec.get("installed"), rec.get("status")
    if status == "older":
        return (f"{f} is in file format {n}, older than format {m} that {kicad} writes: any save in this "
                f"KiCad ({saves}) upgrades it to format {m}, "
                f"and KiCad versions older than that format cannot open the result. Copying a result back "
                f"to the source upgrades the source too.")
    if status == "newer":
        return (f"{f} is in file format {n}, newer than format {m} that {kicad} writes: this KiCad cannot "
                f"load it reliably (checks and edits may miss or drop newer content), and a save would "
                f"write the older format {m}. Use the KiCad version that saved it.")
    if n is None:
        return f"{f} has no (version N) header: its file format could not be compared with what {kicad} writes"
    if status == "unknown":
        return (f"{kicad} could not load {f} (file format {n}) to find the format it writes "
                f"({rec.get('error')}); if the file is newer than this KiCad it cannot be loaded reliably")
    return None


def format_warnings(meta: dict) -> list[str]:
    """Warnings for a source that this KiCad would upgrade on save, or that is newer than this KiCad."""
    formats = meta.get("file_formats") or {}
    kicad = kicad_label(formats)
    out = []
    for kind in ("pcb", "sch"):
        rec = formats.get(kind)
        if rec:
            w = format_warning(rec.get("file"), rec, kicad)
            if w:
                out.append(w)
    return out


def _external_refs(proj_dir: Path, name: str, allowed: Path) -> tuple[list[Path], list[dict]]:
    """(references outside the project folder that may be copied, references that may not).

    Sheet files and ${KIPRJMOD} libraries are copied only when they resolve inside `allowed` (the git work
    tree, else the project folder's parent): anything else, another drive included, is recorded instead.
    """
    sch = proj_dir / f"{name}.kicad_sch"
    refs = [("library", p) for p in _lib_table_refs(proj_dir)] + \
           [("sheet", p) for p in _sheet_refs(proj_dir, sch, set(), allowed)]
    ok, refused = [], []
    for kind, p in refs:
        if hazard := path_hazard(str(p)):  # listed as written; never resolved or stat'ed
            refused.append({"kind": kind, "path": str(p), "reason": f"a {hazard}: not touched or copied"})
            continue
        try:
            if inside(p, proj_dir):
                continue
            within = inside(p, allowed) and Path(os.path.realpath(p)) != Path(os.path.realpath(allowed))
        except (OSError, ValueError):
            within = False
        if within:
            ok.append(p)
        else:
            refused.append({"kind": kind, "path": str(p), "reason": f"outside {allowed} (git work tree, else the "
                            "project folder's parent) or on another drive: not copied"})
    return ok, refused


def warn(messages: list[str]) -> None:
    for w in messages:
        print(f"kai: warning: {w}", file=sys.stderr)


_reserved_destination = ContextVar("kai_reserved_destination", default=None)


@contextmanager
def reserved_run_destination(run_dir: Path, run_name: str):
    """One initializer in one worker may consume this already-reserved destination."""
    if _reserved_destination.get() is not None:
        raise ValueError("nested run reservations are not allowed")
    run_dir = Path(run_dir)
    if (run_dir.parent != RUNS or not inside(run_dir, RUNS)
            or is_link(run_dir) or is_link(run_dir / "scratch")
            or not inside_unlinked(run_dir / "scratch" / "jobs", run_dir)
            or not (run_dir / "scratch" / "jobs").is_dir()):
        raise ValueError("unsafe reserved run destination")
    if any(os.path.lexists(run_dir / name) for name in ("run.json", "original", "work")):
        raise ValueError("reserved destination already initialized or partially copied")
    binding = {"path": run_dir, "name": run_name, "consumed": False}
    token = _reserved_destination.set(binding)
    try:
        yield
        if not binding["consumed"]:
            raise ValueError("initializer did not consume the reserved destination")
    finally:
        _reserved_destination.reset(token)


def new_run_dir(run_name: str) -> tuple[Path, str]:
    """(a new, not yet created folder directly under RUNS, the cleaned run name)."""
    raw_name = run_name
    # Path separators, '..' tricks, drive colons etc. become '_' (letters of any script are kept).
    run_name = re.sub(r"[^\w.-]", "_", run_name).rstrip(".") or "run"
    binding = _reserved_destination.get()
    if binding is not None:
        if binding["consumed"] or binding["name"] != raw_name:
            raise ValueError("reserved destination already consumed or source name changed")
        binding["consumed"] = True
        return binding["path"], run_name
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{run_name}"
    run_dir, n = RUNS / base, 2
    while run_dir.exists():  # a second init in the same second must not copy into the first run
        run_dir, n = RUNS / f"{base}-{n}", n + 1
    if not inside(run_dir, RUNS) or Path(os.path.realpath(run_dir)).parent != Path(os.path.realpath(RUNS)):
        die(f"run folder would not lie directly under {RUNS}: {run_dir}")
    return run_dir, run_name


def copy_sources(run_dir: Path, root: Path, rels: list[str], extra_suffix: tuple = ()) -> tuple[list, list[str]]:
    """Copy root/<rel> (folders or single files) into original/ (then made read-only) and work/; create
    scratch/ and make the run the active one. Returns (source manifest, links/junctions skipped); the
    skipped links are also warned about on stderr."""
    manifest: list = []
    skipped: list = []
    for target in ("original", "work"):
        first = target == "original"
        for rel in rels:
            _copy_tree(root / rel, run_dir / target / rel, manifest if first else None, root,
                       skipped=skipped if first else None, extra_suffix=extra_suffix)
    _make_read_only(run_dir / "original")
    binding = _reserved_destination.get()
    if binding is None or binding["path"] != run_dir or not binding["consumed"]:
        (run_dir / "scratch").mkdir()  # experiment outputs, outside the working copy
    set_active_run(run_dir)  # the tools started from now on keep their temp files in <run>/tmp/
    skipped_links = sorted(p.relative_to(root).as_posix() for p in skipped)
    if skipped_links:
        warn([f"{len(skipped_links)} link(s)/junction(s) in the source were not followed or copied: "
              f"{', '.join(skipped_links[:10])}"])
    return manifest, skipped_links


def finish_run(run_dir: Path, meta: dict, manifest: list, root: Path, profile: str, src: Path) -> Run:
    """Apply the profile, write the source manifest, init-time listing and run.json; journal `init`."""
    apply_profile(run_dir, meta, profile)
    write_json(run_dir / "source-manifest.json", manifest)
    write_json(run_dir / SOURCE_LISTING, {"at": now(), "dirs": meta["copied_dirs"],
                                          "paths": source_listing(root, meta["copied_dirs"])})
    write_json(run_dir / "run.json", meta)
    run = Run(run_dir)
    run.journal("init", source=str(src), kind=run.kind, files=len(manifest), profile=meta["profile"]["_chain"],
                source_git=meta.get("source_git"))
    return run


def init_run(project: str, run_name: str | None = None, profile: str | None = None) -> tuple[Run, dict]:
    src = resolve_project(project)
    proj_dir, name = src.parent, src.stem

    allowed = _git_toplevel(proj_dir) or proj_dir.parent
    external, unresolved = _external_refs(proj_dir, name, allowed)
    # All allowed references share a drive with the project, so commonpath cannot fail.
    root = Path(os.path.commonpath([str(proj_dir)] + [str(p.parent) for p in external])) \
        if external else proj_dir.parent
    top_dirs = sorted({p.relative_to(root).parts[0] for p in external if p.exists()})
    missing = sorted(str(p) for p in external if not p.exists())
    for d in top_dirs:  # a referenced sheet/library folder is copied whole: the same rules as the target
        check_target(root / d, "referenced folder")
    profile = profile or match_profile(name)
    check_profile(profile)  # an unknown profile or a broken settings style is refused before the run folder exists

    run_dir, run_name = new_run_dir(run_name or name)
    proj_rel = proj_dir.relative_to(root)
    manifest, skipped_links = copy_sources(run_dir, root, [proj_rel.as_posix()] + top_dirs)
    tools = tool_versions()
    formats = file_formats(run_dir, proj_rel.as_posix(), name, tools.get("kicad_cli"))
    warn([f"{len(unresolved)} reference(s) outside the allowed root were not copied: "
          f"{', '.join(u['path'] for u in unresolved[:10])}"] if unresolved else [])
    warnings = format_warnings({"file_formats": formats})
    warn(warnings)

    meta = {
        "name": run_name, "created": now(),
        "source_project": str(src), "source_root": str(root),
        "project_rel_dir": str(proj_rel).replace("\\", "/"), "project_name": name,
        "copied_dirs": [str(proj_rel).replace("\\", "/")] + top_dirs,
        "missing_references": missing,
        "unresolved_refs": unresolved, "allowed_root": str(allowed),
        "skipped_links": skipped_links,
        "source_git": source_git_state(proj_dir),
        "tools": tools, "file_formats": formats,
        "gate": {"status": "UNSET", "reason": "", "at": None},
        "accepted": [],
    }
    run = finish_run(run_dir, meta, manifest, root, profile, src)
    run.record_work_pcb()
    note_warnings = profile_notes_warnings(run_dir)
    warn(note_warnings)
    warnings = warnings + note_warnings
    return run, {"run": str(run_dir), "files_copied": len(manifest), "copied_dirs": meta["copied_dirs"],
                 "missing_references": missing, "unresolved_refs": unresolved, "skipped_links": skipped_links,
                 "source_git": meta["source_git"],
                 "profile": meta["profile"]["_chain"],
                 "design_policy": meta["profile"].get("design_policy"), "style": style_info(meta["profile"]),
                 "tools": meta["tools"],
                 "file_formats": formats, "warnings": warnings}


def _source_meaning(result: dict) -> str:
    """One line on source_state, with what the literal exit code says beside it."""
    state, code = result["source_state"], 0 if result["source_unchanged"] else 1
    if state == "identical":
        return "the source is what the run copied"
    if state == "approved_changes":
        return ("every change of the source is a recorded approved source apply or an adopted rule refresh; kai final "
                "accepts it" + ("; exit 1 only says that the source is not what the run copied" if code else ""))
    if state == "drift":
        text = "no record of this run approves the changes in unapproved_source_changes"
    else:
        named = [k for k in ("source_root_problem", "manifest_problems", "unapproved_source_changes",
                             "source_apply_record_errors") if result[k]]
        text = ("the record of the source is damaged, so its changes cannot be judged: see "
                + ", ".join(named + ([] if result["original_unchanged"] else ["original"])))
    return text + ("" if code else "; exit 0 only says that every copied file is unchanged")


def cmd_verify_source(a) -> int:
    result = verify_source(Run.resolve(a.run))
    print_json({"source_state": result["source_state"], "meaning": _source_meaning(result), **result})
    return 0 if result["source_unchanged"] else 1


def _manifest(run: Run) -> tuple[dict, list[str]]:
    """source-manifest.json as {rel: sha256} and the problems that make it unusable."""
    try:
        data = read_json(run.path / "source-manifest.json")
    except (OSError, ValueError) as exc:
        return {}, [f"source-manifest.json is unreadable: {exc}"]
    if not isinstance(data, list):
        return {}, ["source-manifest.json is missing or not a list"]
    out, problems = {}, []
    for rec in data:
        rel = rec.get("rel") if isinstance(rec, dict) else None
        if not _plain_rel(rel) or not isinstance(rec.get("sha256"), str) or rel in out:
            problems.append(f"source-manifest.json entry is malformed or repeated: {str(rec)[:120]}")
        else:
            out[rel] = rec["sha256"]
    return out, problems


def original_check(run: Run, manifest: dict) -> dict:
    """original/ (the baseline every check compares work/ with) against the manifest: same file set, same SHA-256,
    no link or junction, no hard link shared with another file. Files KiCad writes beside a project it loads
    (.kicad_prl, fp-info-cache, locks, autosaves) are listed, not counted as changes."""
    orig = run.tree("original")
    skipped: list = []
    found: dict = {}
    for p in _walk(orig, skipped):
        found[p.relative_to(orig).as_posix()] = p
    changed, shared, added, kicad_written = [], [], [], []
    for rel, p in sorted(found.items()):
        if rel not in manifest:
            (kicad_written if p.name.endswith(_WATCH_SKIP_SUFFIX) or p.name.startswith(_WATCH_SKIP_PREFIX)
             else added).append(rel)
        elif entry_problem(p):
            shared.append(f"{rel} {entry_problem(p)}")
        elif sha256_file(p) != manifest[rel]:
            changed.append(rel)
    missing = sorted(set(manifest) - set(found))
    links = sorted(p.relative_to(orig).as_posix() for p in skipped)
    kinds = kind_errors(run.path, run.meta)
    return {"original_unchanged": not (changed or shared or added or missing or links or kinds),
            "changed": changed, "missing": missing, "added": added, "links": links, "shared": shared,
            "kind_mismatch": kinds, "kicad_written": kicad_written}


def verify_source(run: Run, publish: bool = True) -> dict:
    """The source against the init-time manifest, and the run's original/ against the same manifest: a change to
    either fails the literal `source_unchanged`. Final uses `source_acceptable`, which also admits recorded
    approved source applies but never changes to original/. `publish=False` keeps source-apply's dry run read-only."""
    changed, missing = [], []
    manifest, problems = _manifest(run)
    root_problem = source_root_problem(run.meta)
    root = Path(str(run.meta.get("source_root")))
    for rel, digest in manifest.items() if root_problem is None else ():
        p = root / rel
        if not p.exists():
            missing.append(str(p))
        elif sha256_file(p) != digest:
            changed.append(str(p))
    orig = original_check(run, manifest)
    files_ok = not changed and not missing and not problems and root_problem is None
    result = {"source_unchanged": files_ok and orig["original_unchanged"], "source_files_unchanged": files_ok,
              "changed": changed, "missing": missing, "manifest_problems": problems,
              "source_root_problem": root_problem,
              "original_unchanged": orig["original_unchanged"], "original": orig,
              "note": "source_unchanged is literal; source_acceptable also admits recorded approved applies. "
                      "source_unchanged also requires the run's read-only original/ (the baseline of every "
                      "pre-existing/new and rule comparison) to match the init-time manifest."}
    listing = read_json(run.path / SOURCE_LISTING)
    dirs = listing.get("dirs") if isinstance(listing, dict) else None
    if listing is None:
        result["added_note"] = ("no init-time source listing (run created before source watch): "
                                "files added to the source since init cannot be reported")
    elif root_problem is not None:
        result["added_note"] = "the source root is not looked at (source_root_problem): added files not listed"
    elif not (isinstance(dirs, list) and all(_plain_rel(d) for d in dirs)
              and isinstance(listing.get("paths"), list)):
        result["added_note"] = (f"{SOURCE_LISTING} is malformed (dirs must be plain relative folders): the source "
                                "was not walked for added files")
    else:
        known = set(map(str, listing["paths"]))
        result["added"] = [p for p in source_listing(root, dirs, known) if p not in known]
        result["added_note"] = ("informational: paths (relative to source_root; folders end in '/') present in "
                                "the copied source dirs now but not at init, KiCad's own backups/autosaves/"
                                "locks/caches excluded; may be the user's own work, does not affect "
                                "source_unchanged")
    from .source_apply import classify_source
    result.update(classify_source(run, result))
    if publish:
        write_json(run.reports / "source-check.json", result)
    return result


# --------------------------------------------------------------------------
# cache: reuse a report when inputs and tool versions are unchanged
# --------------------------------------------------------------------------

def cache_valid(run: Run, name: str, key: str) -> bool:
    try:
        meta = read_json(run.reports / f"{name}.cache.json")
    except (ValueError, RecursionError):  # a damaged record proves nothing: the check is made again
        return False
    if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), dict):
        return False
    files = [run.reports / f"{name}.json"]
    if name.startswith("netlist-"):
        files.append(run.reports / f"{name}.parsed.json")
    return (meta.get("key") == key and all(
        inside_unlinked(p, run.path) and p.is_file() and meta["sha256"].get(p.name) == sha256_file(p)
        for p in files))


def cached(run: Run, name: str, key: str):
    if cache_valid(run, name, key):
        return read_json(run.reports / f"{name}.json")
    return None


def inputs_unchanged(run: Run, inputs: dict, target: str = "work") -> bool:
    """Whether the inputs of a check that just finished are still those it started with; a warning if not."""
    from .check_inputs import run_manifest
    if run_manifest(run, inputs["operation"], target) == inputs:
        return True
    print(f"[kai] WARNING: {inputs['operation']} inputs of {target} changed while the check ran; its result is not "
          "kept as current evidence", file=sys.stderr)
    return False


def store_checked(run: Run, name: str, key: str, data, inputs: dict, target: str = "work") -> None:
    """store(), unless the inputs changed during the check: then only the report is written, and the old cache
    record no longer matches it."""
    if inputs_unchanged(run, inputs, target):
        store(run, name, key, data)
    else:
        write_json(run.reports / f"{name}.json", data)
        if os.path.lexists(stale := run.reports / f"{name}.cache.json"):
            remove_file(stale)


def store(run: Run, name: str, key: str, data) -> None:
    write_json(run.reports / f"{name}.json", data)
    files = [run.reports / f"{name}.json"]
    if name.startswith("netlist-"):
        files.append(run.reports / f"{name}.parsed.json")
    write_json(run.reports / f"{name}.cache.json", {"key": key, "at": now(),
               "sha256": {p.name: sha256_file(p) for p in files if p.is_file()}})
