"""Run directory model (`Run`) and project tree copy helpers."""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

from .core import (
    COPY_EXCLUDE_DIRS, COPY_EXCLUDE_SUFFIX, RUNS, _is_link_stat, append_text, copy_file, die, entry_problem, inside,
    inside_unlinked, is_link, now, path_hazard, read_json, set_active_run, sha256_file, write_json,
)


# --------------------------------------------------------------------------
# run directory model
# --------------------------------------------------------------------------

RUN_TREES = ("original", "work")


def _plain_rel(value) -> bool:
    """A relative path of plain names: no drive, anchor, '.', '..' or empty part."""
    return isinstance(value, str) and ":" not in value and all(
        part not in ("", ".", "..") for part in re.split(r"[\\/]", value))


RUN_KINDS = ("project", "library")
# Top-level folders and files of a run that kai writes, deletes or archives: a link or junction there (or a hard
# link for a file) would make kai write or delete outside the run, so Run refuses such a run.
RUN_DIRS = ("scratch", "reports", "tmp", "logs", "snapshots", "candidates", "exports", "analysis", "review",
            "datasheets", "rules-baseline")
RUN_FILES = ("run.json", "journal.jsonl", "profile-notes.md", "review-notes.md", "source-manifest.json",
             "source-listing.json", "critical-nets.json", ".kai-lock")


def layout_errors(run_dir: Path, meta) -> list[str]:
    """kai copies, archives and deletes by run.json's copied_dirs (and, for a project run, project_rel_dir and
    project_name), so they must be plain relative paths that stay strictly inside each of the run's trees with
    no link or junction on the way. A library run's copied_dirs entry may name a single library file.
    A tree that does not exist (yet, or any more) is checked by name only."""
    if not isinstance(meta, dict):
        return [f"run.json is {type(meta).__name__}, expected an object"]
    errors, rels = [], []
    kind = meta.get("kind", "project")
    if kind not in RUN_KINDS:
        errors.append(f"kind is not one of {', '.join(RUN_KINDS)}: {kind!r}")
    dirs = meta.get("copied_dirs")
    if not isinstance(dirs, list) or not dirs:
        errors.append(f"copied_dirs is not a non-empty list of folders: {dirs!r}")
        dirs = []
    project = [] if kind == "library" else [("project_rel_dir", meta.get("project_rel_dir"))]
    for what, rel in [("copied_dirs entry", d) for d in dirs] + project:
        if _plain_rel(rel):
            rels.append((what, rel))
        else:
            errors.append(f"{what} is not a relative path of plain folder names: {rel!r}")
    name = meta.get("project_name")
    if project and (not _plain_rel(name) or re.search(r"[\\/]", name)):
        errors.append(f"project_name is not a plain file name: {name!r}")
    elif project and _plain_rel(meta.get("project_rel_dir")):
        rels.append(("project file", f"{meta['project_rel_dir']}/{name}.kicad_pro"))
    reported = set()  # top-level names already refused: the tree scan below does not repeat them
    for tree in RUN_TREES:
        root = run_dir / tree
        if not inside_unlinked(root, run_dir):
            errors.append(f"{tree}/ is a link or junction")
            reported.add(tree)
            continue
        errors += [f"{what} {rel!r} does not lie inside {tree}/ without a link or junction on the way"
                   for what, rel in rels if not inside_unlinked(root / rel, root)]
    for names, folder, suffix in ((RUN_DIRS, True, "/"), (RUN_FILES, False, "")):
        for name in names:
            if problem := entry_problem(run_dir / name, folder=folder):
                errors.append(f"{name}{suffix} {problem}")
                reported.add(name)
    exempt = run_dir / "work" / meta["project_rel_dir"] / "datasheets" \
        if kind == "project" and _plain_rel(meta.get("project_rel_dir")) else None
    return errors + tree_link_errors(run_dir, exempt, reported)


SCAN_LIMIT = 10  # problems the tree scan lists before it stops


def tree_link_errors(run_dir: Path, hard_links_ok: Path | None = None, skip: set = frozenset()) -> list[str]:
    """The whole run tree, walked with os.scandir and nothing followed: every symlink, junction or other
    name-surrogate reparse point, anywhere, and every regular file that shares its content with another name (a
    hard link) except below `hard_links_ok` (the work project's datasheets/, which kai hard-links to the shared
    datasheet cache on purpose). Kai writes, copies, deletes and archives all over a run, so the run is refused
    as a whole instead of each writer guarding its own path. Top-level names in `skip` are left out."""
    exempt = os.path.normcase(os.path.abspath(hard_links_ok)) if hard_links_ok is not None else None
    errors: list[str] = []
    top = os.path.abspath(run_dir)
    stack = [top]

    def rel(p: str) -> str:
        return Path(os.path.relpath(p, run_dir)).as_posix()

    while stack and len(errors) < SCAN_LIMIT:
        d = stack.pop()
        nd = os.path.normcase(d)
        shared_ok = exempt is not None and (nd == exempt or nd.startswith(exempt + os.sep))
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            errors.append(f"{rel(d)}/ cannot be listed ({exc.strerror or exc})")
            continue
        for e in entries:
            if d == top and e.name in skip:
                continue
            try:
                st = e.stat(follow_symlinks=False)
                if e.is_symlink() or e.is_junction() or _is_link_stat(st):
                    errors.append(f"{rel(e.path)} is a link or junction")
                elif stat.S_ISDIR(st.st_mode):
                    stack.append(e.path)
                elif not stat.S_ISREG(st.st_mode):
                    errors.append(f"{rel(e.path)} is not a regular file or folder")
                elif not shared_ok and (n := os.lstat(e.path).st_nlink) > 1:  # scandir leaves st_nlink 0 on Windows
                    errors.append(f"{rel(e.path)} is a hard link shared with {n - 1} other name(s)")
            except OSError as exc:
                errors.append(f"{rel(e.path)} cannot be inspected ({exc.strerror or exc})")
    return errors[:SCAN_LIMIT]


def kind_errors(run_dir: Path, meta: dict) -> list[str]:
    """run.json's kind checked against original/ (kai's read-only copy of the source): a project run needs its
    .kicad_pro there; a library run needs at least one library there and no .kicad_pro."""
    orig = run_dir / "original"
    if meta.get("kind", "project") == "project":
        pro = orig / str(meta.get("project_rel_dir")) / f"{meta.get('project_name')}.kicad_pro"
        return [] if pro.is_file() and not is_link(pro) else [
            f"kind is project, but original/ has no {meta.get('project_rel_dir')}/{meta.get('project_name')}"
            ".kicad_pro"]
    pros, libs = [], 0
    for rel in meta.get("copied_dirs") or []:
        for p in _walk(orig / rel):
            low = p.name.lower()
            if low.endswith(".kicad_pro"):
                pros.append(p.relative_to(orig).as_posix())
            elif low.endswith(".kicad_sym") or (low.endswith(".kicad_mod") and p.parent.name.lower().endswith(".pretty")):
                libs += 1
    errors = [f"kind is library, but original/ holds a KiCad project: {', '.join(pros[:3])}"] if pros else []
    if not libs:
        errors.append("kind is library, but original/ holds no symbol or footprint library")
    return errors

class Run:
    def __init__(self, path: Path):
        self.path = Path(path).resolve()
        # Only real folders directly under runs/: no junction/symlink out of it, no archive/<run>/records.
        if os.path.normcase(str(self.path.parent)) != os.path.normcase(os.path.realpath(RUNS)):
            die(f"not a run folder directly under {RUNS} (after resolving links/junctions): {path}")
        self.meta_path = self.path / "run.json"
        if not self.meta_path.exists():
            die(f"not a kai run directory: {self.path}")
        self.meta = read_json(self.meta_path)
        errors = layout_errors(self.path, self.meta)
        if errors:
            die(f"run {self.path.name} refused, its run.json is unusable or an entry kai writes is a link: "
                f"{'; '.join(errors[:5])}")
        set_active_run(self.path)  # tools kai starts from now on keep their temp files in <run>/tmp/

    @classmethod
    def resolve(cls, ref: str) -> "Run":
        from .core import PORTABLE
        p = Path(ref)
        if PORTABLE:
            if path_hazard(str(ref)):
                die("unsafe portable run reference")
            if p.name == str(ref):
                # Resolve an ID in this release even if a same-named folder exists in cwd.
                p = RUNS / p
                if not os.path.lexists(p) and RUNS.exists():
                    matches = [d for d in RUNS.iterdir() if str(ref) in d.name]
                    if len(matches) != 1:
                        die(f"run not found or ambiguous: {ref}")
                    p = matches[0]
            if (Path(os.path.abspath(p)).parent != RUNS or ".." in p.parts
                    or entry_problem(p, folder=True) or not p.is_dir()):
                die(f"expected a real run folder directly under {RUNS}")
            return cls(p)
        if not p.exists():
            matches = sorted(RUNS.glob(f"*{ref}*")) if RUNS.exists() else []
            if len(matches) != 1:
                die(f"run not found or ambiguous: {ref}")
            p = matches[0]
        return cls(p)

    def save(self) -> None:
        write_json(self.meta_path, self.meta)

    @property
    def kind(self) -> str:
        """"project" (a .kicad_pro and what it references) or "library" (symbol/footprint libraries)."""
        return self.meta.get("kind", "project")

    @property
    def reports(self) -> Path:
        return self.path / "reports"

    def tree(self, target: str = "work") -> Path:
        return self.path / target

    def project_files(self, target: str = "work") -> dict:
        base = self.tree(target) / self.meta["project_rel_dir"]
        name = self.meta["project_name"]
        return {
            "dir": base,
            "pro": base / f"{name}.kicad_pro",
            "sch": base / f"{name}.kicad_sch",
            "pcb": base / f"{name}.kicad_pcb",
        }

    def journal(self, event: str, **data) -> None:
        rec = {"at": now(), "event": event, **data}
        append_text(self.path / "journal.jsonl", json.dumps(rec, ensure_ascii=False) + "\n")

    def record_work_pcb(self) -> None:
        """Remember the work PCB hash so edits made outside kai can be detected."""
        pcb = self.project_files("work")["pcb"]
        if pcb.exists():
            self.meta["work_pcb_sha256"] = sha256_file(pcb)
            self.save()

    def work_pcb_unjournaled(self) -> bool:
        pcb = self.project_files("work")["pcb"]
        known = self.meta.get("work_pcb_sha256")
        return bool(known) and (not pcb.exists() or sha256_file(pcb) != known)  # a recorded PCB now gone: changed

    def gate_banner(self) -> str | None:
        from .export import gate_integrity
        gi = gate_integrity(self)
        if gi["invalidated"]:
            return (f"SCHEMATIC GATE = INVALIDATED ({'; '.join(gi['reasons'])}): "
                    "routing output is an UNVERIFIED EXPERIMENT, not a production design.")
        if gi["status"] != "PASS":
            return (f"SCHEMATIC GATE = {gi['status']}: routing output is an UNVERIFIED EXPERIMENT, "
                    "not a production design.")
        return None


def read_journal(run_dir: Path) -> list[dict]:
    """The run's journal events, oldest first (a line cut short by a crash is skipped)."""
    p = run_dir / "journal.jsonl"
    events = []
    for ln in p.read_bytes().split(b"\n") if p.exists() else []:  # splitlines() also ends a line at U+2028 in a text
        try:
            events.append(json.loads(ln.decode("utf-8")))
        except ValueError:
            pass
    return events


# --------------------------------------------------------------------------
# init: copy the project into a run (originals are only read)
# --------------------------------------------------------------------------

def _resolved(p: Path) -> Path:
    try:
        return p.resolve()
    except (OSError, ValueError):  # a name the OS rejects: kept as written; init reports it as not copyable
        return p


def _lib_table_refs(proj_dir: Path) -> list[Path]:
    """Absolute paths of ${KIPRJMOD}-relative library entries."""
    refs = []
    for table in ("sym-lib-table", "fp-lib-table"):
        f = proj_dir / table
        if not f.exists():
            continue
        for uri in re.findall(r'\(uri\s+"([^"]+)"\)', f.read_text(encoding="utf-8", errors="replace")):
            if "${KIPRJMOD}" in uri:
                rel = uri.replace("${KIPRJMOD}", "").lstrip("/\\")
                refs.append(_ref(proj_dir, rel))
    return refs


def _ref(base: Path, rel: str) -> Path:
    """A referenced path: `rel` itself, as written, when path_hazard refuses it (joining could hide a
    drive-relative or stream path behind the folder's own drive), base/rel as written when that is refused,
    else base/rel resolved."""
    if path_hazard(rel):
        return Path(rel)
    p = base / rel
    return p if path_hazard(str(p)) else _resolved(p)


def _sheet_refs(proj_dir: Path, sch: Path, seen: set, root: Path | None = None) -> list[Path]:
    """Hierarchical sheet files referenced from a schematic (recursive).

    With `root`, sheets outside it are listed but not opened (init records them instead of copying). A reference
    path_hazard refuses (UNC, device, drive-relative, root-relative, stream) is listed as written and never
    resolved, stat'ed or opened: callers check path_hazard before touching what this returns.
    """
    out = []
    if sch in seen or path_hazard(str(sch)) or (root is not None and not inside_unlinked(sch, root)) or not sch.is_file():
        return out
    seen.add(sch)
    text = sch.read_text(encoding="utf-8", errors="replace")
    # KiCad 7+ names the field "Sheetfile"; KiCad 6 files (still loaded by KiCad 10) say "Sheet file".
    for rel in re.findall(r'\(property\s+"Sheet ?file"\s+"([^"]+)"', text):
        child = _ref(sch.parent, rel)
        out.append(child)
        if not path_hazard(str(child)):
            out.extend(_sheet_refs(proj_dir, child, seen, root))
    return out


def _walk(src: Path, skipped: list | None = None, dir_ok=lambda name: True, file_ok=lambda name: True,
          vanished_ok: bool = False):
    """Files under src (src itself when it is a file). Links and junctions (src included) are neither
    followed nor yielded; they are appended to `skipped` (os.walk itself follows junctions on Windows).
    vanished_ok: an entry removed while the walk runs (another kai command at work) is skipped instead of raising
    FileNotFoundError; for sizing only, copies stay strict."""
    def link(p) -> bool | None:  # is_link; None for an entry gone meanwhile when vanished_ok
        try:
            return is_link(p)
        except FileNotFoundError:
            if vanished_ok:
                return None
            raise

    if not os.path.lexists(src):
        return
    if (lk := link(src)) is None:
        return
    if lk:
        if skipped is not None:
            skipped.append(Path(src))
        return
    if os.path.isfile(src):
        if file_ok(Path(src).name):
            yield Path(src)
        return
    for root, dirs, files in os.walk(src):
        keep = []
        for d in dirs:
            if not dir_ok(d) or (lk := link(os.path.join(root, d))) is None:
                continue
            if lk:
                if skipped is not None:
                    skipped.append(Path(root) / d)
                continue
            keep.append(d)
        dirs[:] = keep
        for name in files:
            p = Path(root) / name
            if not file_ok(name) or (lk := link(p)) is None:
                continue
            if lk:
                if skipped is not None:
                    skipped.append(p)
                continue
            yield p


def _iter_tree(src: Path, extra_exclude: frozenset = frozenset(), extra_suffix: tuple = (),
               skipped: list | None = None):
    """Project files under src, skipping caches, backups, locks, autosaves and links (see _walk).
    `extra_suffix` (lower case) is matched case-insensitively."""
    yield from _walk(
        src, skipped,
        lambda d: d not in COPY_EXCLUDE_DIRS and d not in extra_exclude and not d.endswith("-backups"),
        lambda f: not f.endswith(COPY_EXCLUDE_SUFFIX) and not f.lower().endswith(extra_suffix)
        and not f.startswith(("_autosave-", "~")))


def _copy_tree(src: Path, dst: Path, manifest: list | None = None, rel_root: Path | None = None,
               extra_exclude: frozenset = frozenset(), skipped: list | None = None, extra_suffix: tuple = ()):
    for s in _iter_tree(src, extra_exclude, extra_suffix, skipped=skipped):
        d = dst / s.relative_to(src)
        copy_file(s, d, writable=False)  # like copy2, but a link planted in an existing dst is replaced
        if manifest is not None:
            manifest.append({
                "rel": str(s.relative_to(rel_root)).replace("\\", "/"),
                "source": str(s), "sha256": sha256_file(s), "size": s.stat().st_size,
            })


def _make_read_only(tree: Path) -> None:
    for root, _dirs, files in os.walk(tree):
        for name in files:
            p = Path(root) / name
            p.chmod(p.stat().st_mode & ~stat.S_IWRITE)
