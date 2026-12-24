"""Project profiles: loading, matching and applying per-project policy."""
from __future__ import annotations

import os
import re
from pathlib import Path

from .core import LABEL_RE, PROFILES, SETTINGS, die, inside, path_hazard, read_json, write_text
from .run import Run
from .style import parse_style


# --------------------------------------------------------------------------
# project profiles: per-project policy and review defaults (profiles/*.json,
# private ones in profiles/local/ which git ignores)
# --------------------------------------------------------------------------

def _profile_file(name: str) -> Path | None:
    if not isinstance(name, str) or not LABEL_RE.fullmatch(name):
        die(f"profile name must match {LABEL_RE.pattern}: {name!r}")
    for base in (PROFILES / "local", PROFILES):
        p = base / f"{name}.json"
        if p.exists():
            if not inside(p, PROFILES):  # e.g. a link, or a Windows device name such as NUL
                die(f"profile {name!r} resolves outside {PROFILES}: {os.path.realpath(p)}")
            return p
    return None


def load_profile(name: str, _seen: tuple = ()) -> dict:
    """Merged profile: `extends` chains are applied parent-first, child keys win."""
    path = _profile_file(name)
    if path is None:
        die(f"profile not found: {name} (looked in profiles/local and profiles)")
    if name in _seen:
        die(f"profile cycle: {' -> '.join(_seen + (name,))}")
    data = read_json(path, {})
    parent = load_profile(data["extends"], _seen + (name,)) if data.get("extends") else {}
    merged = {**parent, **{k: v for k, v in data.items() if k not in ("notes", "match", "extends")}}
    if isinstance(parent.get("critical"), dict) and isinstance(data.get("critical"), dict):
        merged["critical"] = {**parent["critical"], **data["critical"]}
    if isinstance(parent.get("jlcpcb"), dict) and isinstance(data.get("jlcpcb"), dict):
        merged["jlcpcb"] = {**parent["jlcpcb"], **data["jlcpcb"]}
    if "style" in data:  # replaces the parent's as a whole; null switches the style off
        merged["style"] = parse_style(data["style"], f"profile {name!r}")
    if "assembly" in data:  # each of its lists replaces the parent's as a whole
        merged["assembly"] = {**parent.get("assembly", {}), **parse_assembly(data["assembly"], f"profile {name!r}")}
    if "assembly_layout" in data:
        layout = data["assembly_layout"]
        if layout is not None and (not isinstance(layout, str) or not layout.strip() or not layout.isprintable()):
            die(f"profile {name!r}: assembly_layout must be a name on one line, or null: {layout!r}")
    notes = []
    if data.get("notes"):
        note = path.parent / str(data["notes"])
        if not isinstance(data["notes"], str) or not inside(note, PROFILES):
            die(f"profile {name!r}: notes must be a file inside {PROFILES}: {data['notes']!r}")
        notes.append(str(note))
    merged["_notes"] = parent.get("_notes", []) + notes
    merged["_chain"] = parent.get("_chain", []) + [name]
    return merged


def parse_assembly(value, where: str) -> dict:
    """A profile's `assembly` section (envelopes, heights and loops of kai pcb assembly), checked."""
    from .pcb_assembly import validate_section
    from .pcb_contract import ContractError
    try:
        return validate_section(value)
    except ContractError as exc:
        die(f"{where}: {exc}")


def match_profile(project_name: str) -> str:
    import fnmatch
    for base in (PROFILES / "local", PROFILES):
        for p in sorted(base.glob("*.json")):
            if any(fnmatch.fnmatch(project_name, g) for g in read_json(p, {}).get("match", [])):
                return p.stem
    return "default"


def settings_style() -> dict | None:
    """kai.settings.json's `style`, the machine's default routing style (checked; None when it sets none)."""
    return parse_style(SETTINGS.get("style"), "kai.settings.json")


def check_profile(name: str) -> None:
    """Refuses an unknown or broken profile, or a broken kai.settings.json style, before a run folder exists."""
    load_profile(name)
    settings_style()


def apply_profile(run_dir: Path, meta: dict, name: str) -> dict:
    """Records the merged profile in `meta` and writes <run>/profile-notes.md. When no profile of the chain sets a
    `style` (null included), the style of kai.settings.json, the machine's default, applies (`_style_from`)."""
    prof = load_profile(name)
    if "style" not in prof and (default := settings_style()) is not None:
        prof["style"], prof["_style_from"] = default, "kai.settings.json"
    meta["profile"] = {k: v for k, v in prof.items() if k != "_notes"}
    parts = [f"<!-- profile chain: {' -> '.join(prof['_chain'])} -->"]
    for note in prof["_notes"]:
        p = Path(note)
        if p.exists():
            parts.append(p.read_text(encoding="utf-8").strip())
    write_text(run_dir / "profile-notes.md", "\n\n".join(parts) + "\n")
    return prof


def run_profile(run: "Run") -> dict:
    return run.meta.get("profile") or {}


def run_style(run: "Run") -> dict | None:
    """The routing style of the run's profile (kailib.style), None when it defines none. A run created before the
    profile or kai.settings.json gained a style picks it up with `kai profile <run> --set <its profile>` (without
    --set, the profile is matched again by name)."""
    return parse_style(run_profile(run).get("style"), f"run {run.path.name} profile")


def style_info(prof: dict) -> dict | None:
    """A run profile record's routing style for command output, with where it came from; None without one."""
    style = prof.get("style")
    return {**style, "from": prof.get("_style_from", "profile")} if style else None


_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_DRIVE_PATH_START_RE = re.compile(r"^[A-Za-z]:[\\/]")
_PLAIN_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:/\\])([A-Za-z]:[\\/][^\s`\"'<>|*()\[\]{},;\u2026]+)")
_CLI_SPLIT_RE = re.compile(r"\s+(?:--|-[A-Za-z]|/[A-Za-z]|&&|\|\||[|;])")
_PLACEHOLDER_MARKERS = ("<", ">", "*", "?", "|", "\u2026", "...", "{{", "}}")


def _clean_path_candidate(raw: str, *, from_code: bool) -> str | None:
    text = raw.strip()
    if not text or not _DRIVE_PATH_START_RE.match(text):
        return None
    if from_code:
        trimmed = text.rstrip(".,;:)]}")
        if not any(m in trimmed for m in _PLACEHOLDER_MARKERS) and not path_hazard(trimmed):
            if len(trimmed) > 3 and os.path.exists(trimmed):
                return trimmed
        m = _CLI_SPLIT_RE.search(text)
        if m:
            text = text[:m.start()].strip()
    text = text.rstrip(".,;:)]}")
    if len(text) <= 3 or any(m in text for m in _PLACEHOLDER_MARKERS):
        return None
    if path_hazard(text):
        return None
    return text


def missing_profile_paths(notes_text: str) -> list[str]:
    """Concrete local drive-letter absolute paths referenced in profile notes that do not exist."""
    cleaned = _HTML_COMMENT_RE.sub("", notes_text)
    candidates: list[str] = []

    def _collect_backtick(match: re.Match) -> str:
        cand = _clean_path_candidate(match.group(1), from_code=True)
        if cand:
            candidates.append(cand)
        return " "

    remainder = _BACKTICK_RE.sub(_collect_backtick, cleaned)
    for match in _PLAIN_DRIVE_PATH_RE.finditer(remainder):
        cand = _clean_path_candidate(match.group(1), from_code=False)
        if cand:
            candidates.append(cand)

    missing: list[str] = []
    seen: set[str] = set()
    for cand in candidates:
        key = os.path.normcase(cand.rstrip("\\/"))
        if key in seen:
            continue
        seen.add(key)
        try:
            exists = os.path.exists(cand)
        except OSError:
            exists = False
        if not exists:
            missing.append(cand)
    return missing


def profile_notes_warnings(run_dir: Path) -> list[str]:
    """Warnings for missing absolute paths referenced in <run>/profile-notes.md."""
    notes_path = run_dir / "profile-notes.md"
    if not notes_path.is_file():
        return []
    try:
        text = notes_path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [f"profile-notes.md references missing path: {p}" for p in missing_profile_paths(text)]
