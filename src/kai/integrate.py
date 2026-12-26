"""Install and inspect the entry skill and the user PATH."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
from pathlib import Path
from typing import Any

from .core import PORTABLE, WORKBENCH, data_root_info, die, print_json

SKILL_NAME = "kicad-verify-route"


def _home_dir() -> Path:
    if os.name == "nt":
        up = os.environ.get("USERPROFILE")
        if up:
            return Path(up)
    return Path.home()


def skill_source_dir(workbench: Path) -> Path:
    """Return the Git-tracked single-source directory for the entry skill."""
    return Path(workbench) / "skills" / SKILL_NAME


def skill_tree_digest(skill_dir: Path) -> str | None:
    """Return a deterministic SHA-256 over SKILL.md and 1-level references/*.md (LF-normalized)."""
    root = Path(skill_dir)
    skill_md = root / "SKILL.md"
    if not skill_md.is_file():
        return None
    files: list[tuple[str, Path]] = [("SKILL.md", skill_md)]
    refs_dir = root / "references"
    if refs_dir.is_dir():
        for ref in sorted(refs_dir.iterdir(), key=lambda p: p.name.casefold()):
            if ref.is_file() and ref.suffix.lower() == ".md":
                files.append((f"references/{ref.name}", ref))
    h = hashlib.sha256()
    for rel, path in files:
        try:
            raw = path.read_bytes().replace(b"\r\n", b"\n")
        except OSError:
            return None
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(raw)
        h.update(b"\0")
    return h.hexdigest()


def skill_status(workbench: Path, *, home: Path | None = None) -> dict[str, Any]:
    """Inspect the SSOT entry skill and compare any installed host junctions/copies against this CLI."""
    h = _home_dir() if home is None else Path(home)
    src_dir = skill_source_dir(workbench)
    src_real = os.path.normcase(os.path.realpath(src_dir))
    src_digest = skill_tree_digest(src_dir)
    exists = src_digest is not None
    hosts: dict[str, dict[str, Any]] = {}
    for label, link in (
        ("agents", h / ".agents" / "skills" / SKILL_NAME),
        ("claude", h / ".claude" / "skills" / SKILL_NAME),
    ):
        installed = os.path.lexists(link)
        is_link = _is_reparse_link(link) if installed else False
        target = os.path.realpath(link) if installed else None
        points_to_source = bool(installed and target and os.path.normcase(target) == src_real)
        digest = skill_tree_digest(link) if (installed and link.is_dir()) else None
        host_matches = bool(exists and digest is not None and digest == src_digest) if installed else None
        hosts[label] = {
            "path": str(link),
            "installed": installed,
            "is_link": is_link,
            "target": target,
            "points_to_source": points_to_source,
            "sha256": digest,
            "matches_cli": host_matches,
        }
    installed_hosts = [info for info in hosts.values() if info["installed"]]
    if not exists:
        matches_cli: bool | None = False
    elif installed_hosts:
        matches_cli = all(info["matches_cli"] is True for info in installed_hosts)
    else:
        matches_cli = None
    mismatched_hosts = [lbl for lbl, info in hosts.items() if info["installed"] and info["matches_cli"] is not True]
    return {
        "source": str(src_dir),
        "exists": exists,
        "source_sha256": src_digest,
        "matches_cli": matches_cli,
        "mismatched_hosts": mismatched_hosts,
        "hosts": hosts,
    }


def _is_reparse_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    isj = getattr(os.path, "isjunction", None)
    if callable(isj) and isj(path):
        return True
    if os.name == "nt":
        try:
            attrs = getattr(os.lstat(path), "st_file_attributes", 0)
            return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False


def launcher_path(workbench: Path) -> Path:
    if os.name == "nt" and PORTABLE:
        return workbench / "kai.ps1"
    return workbench / "bin" / ("kai.exe" if os.name == "nt" else "kai")


def ensure_bin_launcher(workbench: Path) -> Path:
    """Materialize the native PE `bin/kai.exe` launcher from `.venv/Scripts/kai.exe` (removes legacy `bin/kai.cmd`)."""
    wb = Path(workbench)
    if PORTABLE or os.name != "nt":
        launcher = launcher_path(wb)
        if not launcher.is_file():
            raise ValueError(f"missing workbench launcher: {launcher}")
        return launcher
    bin_dir = wb / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    legacy_cmd = bin_dir / "kai.cmd"
    src_exe = wb / ".venv" / "Scripts" / "kai.exe"
    if not src_exe.is_file():
        raise ValueError(f"installed console script not found: {src_exe} (run setup.ps1 or `uv pip install -e .`)")
    dst_exe = bin_dir / "kai.exe"
    data = src_exe.read_bytes()
    if not dst_exe.is_file() or dst_exe.read_bytes() != data:
        from .pdfshim import _publish_bytes
        _publish_bytes(dst_exe, data)
    if legacy_cmd.is_file():
        legacy_cmd.unlink(missing_ok=True)
    return dst_exe


def _link_dir(target: Path, link: Path, *, force: bool = False) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    target_real = os.path.normcase(os.path.realpath(target))
    if os.path.lexists(link):
        is_reparse = _is_reparse_link(link)
        if not is_reparse:
            if not force:
                raise ValueError(f"{link} exists as a real folder/file (not a link); refusing to overwrite without --force")
            if link.is_dir():
                shutil.rmtree(link)
            else:
                link.unlink()
        else:
            existing_real = os.path.normcase(os.path.realpath(link))
            if existing_real == target_real:
                return
            if not force:
                raise ValueError(
                    f"{link} already points to another location ({os.path.realpath(link)}); "
                    "refusing to overwrite without --force"
                )
            if os.name == "nt" and os.path.isdir(link):
                os.rmdir(link)
            else:
                link.unlink()
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def integrate_skill(workbench: Path, *, home: Path | None = None, force: bool = False) -> dict:
    h = _home_dir() if home is None else Path(home)
    src_dir = skill_source_dir(workbench)
    skill_md = src_dir / "SKILL.md"
    if not skill_md.is_file():
        raise ValueError(f"entry skill not found: {skill_md}")
    links = [
        h / ".agents" / "skills" / SKILL_NAME,
        h / ".claude" / "skills" / SKILL_NAME,
    ]
    for link in links:
        _link_dir(src_dir, link, force=force)
    return {"host": "skill", "source": str(src_dir), "skill_md": str(skill_md), "links": [str(p) for p in links]}


def uninstall_skill(workbench: Path, *, home: Path | None = None, force: bool = False) -> dict:
    h = _home_dir() if home is None else Path(home)
    src_real = os.path.normcase(os.path.realpath(skill_source_dir(workbench)))
    removed = []
    for link in (h / ".agents" / "skills" / SKILL_NAME, h / ".claude" / "skills" / SKILL_NAME):
        if not os.path.lexists(link):
            continue
        if not _is_reparse_link(link):
            continue
        if not force and os.path.normcase(os.path.realpath(link)) != src_real:
            raise ValueError(f"{link} points elsewhere ({os.path.realpath(link)}); refusing to remove without --force")
        if os.name == "nt" and os.path.isdir(link):
            os.rmdir(link)
        else:
            link.unlink()
        removed.append(str(link))
    return {"host": "skill", "removed": removed}


def integrate_path(workbench: Path) -> dict:
    if PORTABLE:
        raise ValueError(f"portable releases do not install a PATH launcher. Use {launcher_path(workbench)}")
    if os.name != "nt":
        raise ValueError("`kai integrate path` manages the Windows HKCU user PATH only")
    import ctypes
    import winreg

    launcher = ensure_bin_launcher(workbench)
    bin_dir = str(workbench / "bin")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        try:
            cur, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            cur, kind = "", winreg.REG_EXPAND_SZ
        parts = [p for p in str(cur).split(";") if p]
        if any(p.rstrip("\\").casefold() == bin_dir.rstrip("\\").casefold() for p in parts):
            return {"host": "path", "entry": bin_dir, "launcher": str(launcher), "changed": False}
        new_val = ";".join([*parts, bin_dir])
        winreg.SetValueEx(key, "Path", 0, kind, new_val)
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)
    return {"host": "path", "entry": bin_dir, "launcher": str(launcher), "changed": True}


def uninstall_path(workbench: Path) -> dict:
    if PORTABLE:
        raise ValueError("portable releases do not manage the user PATH")
    if os.name != "nt":
        raise ValueError("`kai integrate uninstall path` manages the Windows HKCU user PATH only")
    import ctypes
    import winreg

    bin_dir = str(workbench / "bin").rstrip("\\").casefold()
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        try:
            cur, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            return {"host": "path", "removed": False}
        parts = [p for p in str(cur).split(";") if p]
        kept = [p for p in parts if p.rstrip("\\").casefold() != bin_dir]
        if len(kept) == len(parts):
            return {"host": "path", "removed": False}
        winreg.SetValueEx(key, "Path", 0, kind, ";".join(kept))
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)
    return {"host": "path", "removed": True}


def integration_status(workbench: Path, *, home: Path | None = None) -> dict:
    skill = skill_status(workbench, home=home)
    links = {name: info["target"] for name, info in skill["hosts"].items()}
    launcher = launcher_path(workbench)
    return {"workbench": str(workbench), "hosts": {"skill": links},
            "data_root": data_root_info(),
            "launcher": str(launcher), "on_path": shutil.which("kai")}


def add_parser(subparsers) -> None:
    parser = subparsers.add_parser("integrate", help="manage the entry skill and Windows user PATH")
    commands = parser.add_subparsers(dest="integrate_cmd", required=True)
    status = commands.add_parser("status", help="show skill links and the active launcher")
    status.set_defaults(fn=cmd_integrate_status)
    for action in ("install", "uninstall"):
        sub = commands.add_parser(action)
        sub.add_argument("target", choices=("skill", "path"))
        sub.add_argument("--force", action="store_true", help="replace or remove foreign skill links")
        sub.set_defaults(fn=cmd_integrate)


def cmd_integrate_status(_a) -> int:
    print_json(integration_status(WORKBENCH))
    return 0


def cmd_integrate(a) -> int:
    install = a.integrate_cmd == "install"
    try:
        if a.target == "skill":
            action = integrate_skill if install else uninstall_skill
            result = action(WORKBENCH, force=a.force)
        else:
            if a.force:
                die("--force applies only to skill links")
            result = (integrate_path if install else uninstall_path)(WORKBENCH)
    except (ValueError, OSError) as exc:
        die(str(exc))
    print_json(result)
    return 0
