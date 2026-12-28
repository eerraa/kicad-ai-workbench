"""Common setup for setup.sh and setup.ps1. Uses the standard library only."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import uuid
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
WINDOWS = os.name == "nt"
SCRIPTS = "Scripts" if WINDOWS else "bin"
EXE = ".exe" if WINDOWS else ""


def reject_link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
        raise ValueError(f"Refusing linked setup path: {path}")


def check_layout(root):
    for name in (".kai-portable", ".venv", ".venv/pyvenv.cfg", ".venv/.kai-root",
                 f".venv/{SCRIPTS}", "kai.settings.json", "bin", "bin/kai", "bin/kai.exe",
                 "tools", "tools/lock.json", "tools/kicad-happy", "tools/kicad-happy/.git",
                 "tools/freerouting", "tools/jre", "tools/pcb-native"):
        reject_link(root / name)
    portable = (root / ".kai-portable").exists() or not (root / ".git").exists()
    if portable:
        for name in ("runs", "archive", ".kai-state", ".kai-state/tmp", ".kai-state/kicad-config",
                     ".kai-state/datasheets", ".kai-state/freerouting"):
            reject_link(root / name)
        if (root / "bin/kai.exe").exists():
            raise ValueError("Move the old bin/kai.exe out of this portable release before setup")
    if not (root / "skills/kicad-verify-route/SKILL.md").is_file():
        raise ValueError("Missing skills/kicad-verify-route/SKILL.md")
    return portable


def check_kicad(folder, python, scratch):
    """Probe the actual CLI and bindings separately, before installing any packages."""
    with tempfile.TemporaryDirectory(dir=scratch) as temp:
        env = dict(os.environ, TMPDIR=temp, TEMP=temp, TMP=temp,
                   KICAD_CONFIG_HOME=str(Path(temp) / "config"), KICAD_CACHE_HOME=str(Path(temp) / "cache"),
                   XDG_CONFIG_HOME=temp, XDG_CACHE_HOME=temp, XDG_DATA_HOME=temp, XDG_STATE_HOME=temp,
                   WXSUPPRESS_SIZER_FLAGS_CHECK="1")

        def probe(command, name):
            try:
                # The probe runs inside the private scratch directory. Before locale
                # initialization KiCad can otherwise discard non-ASCII paths.
                child = env
                if sys.platform == "linux" and not temp.isascii():
                    child = dict(env, KICAD_CONFIG_HOME="/proc/self/cwd/config",
                                 KICAD_CACHE_HOME="/proc/self/cwd/cache")
                    for key in ("TMPDIR", "TEMP", "TMP", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
                                "XDG_DATA_HOME", "XDG_STATE_HOME"):
                        child[key] = "/proc/self/cwd"
                result = subprocess.run(command, env=child, cwd=temp, timeout=30, capture_output=True,
                                        text=True, encoding="utf-8", errors="replace", check=True)
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError(f"Cannot run {name} via {command[0]}: {exc} {getattr(exc, 'stderr', '')}") from exc
            version = result.stdout.strip()
            match = re.fullmatch(r"(10\.0\.\d+)(?:[+-].*)?", version)
            if not match:
                raise ValueError(f"{name} requires KiCad 10.0.x, found {version!r} via {command[0]}")
            return match[1]

        cli = probe([folder / f"kicad-cli{EXE}", "version"], "kicad-cli")
        pcb = probe([python, "-s", "-c", "import pcbnew; print(pcbnew.Version())"], "pcbnew")
        if cli != pcb:
            raise ValueError(f"KiCad CLI {cli} and pcbnew {pcb} must match")
        print(f"KiCad {cli} in {folder}, pcbnew via {python}", flush=True)


def install_happy(path, pin):
    """Reuse the pinned tool and never reset or overwrite local edits."""
    marker = path / "lock-sha256.txt"
    analyzer = path / "skills/kicad/scripts/analyze_schematic.py"
    if path.exists():
        reject_link(marker)
        if analyzer.is_file():
            if marker.is_file() and marker.read_text(encoding="ascii").strip() == pin["sha256"]:
                return
            if (path / ".git").is_dir():
                head = subprocess.check_output(["git", "-C", path, "rev-parse", "HEAD"], text=True).strip()
                if head == pin["commit"] and not subprocess.call(["git", "-C", path, "diff", "--quiet", "HEAD"]):
                    return
        raise ValueError(f"Move the existing, unrecognized {path} aside before installing the pinned version")
    with urlopen(pin["archive"], timeout=90) as response:
        data = response.read(16 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != pin["sha256"]:
        raise ValueError("kicad-happy SHA-256 mismatch")
    with tempfile.TemporaryDirectory(dir=path.parent) as temp, ZipFile(io.BytesIO(data)) as archive:
        if archive.comment != pin["commit"].encode():
            raise ValueError("kicad-happy archive commit mismatch")
        archive.extractall(temp)
        stage = Path(temp) / f"kicad-happy-{pin['commit']}"
        if not (stage / analyzer.relative_to(path)).is_file():
            raise ValueError("Missing kicad-happy analyzer")
        (stage / marker.name).write_text(pin["sha256"], encoding="ascii")
        stage.rename(path)


def install_env(root, version, extras, portable):
    """Only reuse an environment built for this exact root and Python version."""
    venv = root / ".venv"
    marker = venv / ".kai-root"
    config = venv / "pyvenv.cfg"
    python = venv / SCRIPTS / f"python{EXE}"
    current = (marker.is_file() and marker.read_bytes() == str(root).encode()
               and python.is_file() and config.is_file()
               and f"version_info = {version}" in config.read_text(encoding="utf-8").splitlines())
    backup = None
    if not current and venv.exists():
        if not config.is_file():
            raise ValueError(f"Refusing to replace an unrecognized directory: {venv}")
        backup = root / "tools" / f".replaced-venv-{uuid.uuid4().hex}"
        venv.rename(backup)
    try:
        if not current:
            subprocess.run(["uv", "venv", "--no-config", "--python", version, venv], cwd=root, check=True)
        subprocess.run(["uv", "pip", "install", "--no-config", "--python", python,
                        "--reinstall-package", "kicad-ai-workbench", "-e", f".[{','.join(extras)}]"],
                       cwd=root, check=True)
        if portable:
            # This console script would keep the old absolute interpreter path after a move.
            (venv / SCRIPTS / f"kai{EXE}").unlink(missing_ok=True)
        marker.write_bytes(str(root).encode())
    except BaseException:
        if not current:
            if venv.exists():
                shutil.rmtree(venv)
            if backup:
                backup.rename(venv)
        raise
    if backup:
        if (backup / ".kai-root").is_file():
            shutil.rmtree(backup)
        else:
            print(f"Previous unmanaged environment retained at {backup}")
    return python


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kicad-bin", type=Path, default=os.getenv("KAI_KICAD_BIN"))
    parser.add_argument("--kicad-python", type=Path, default=os.getenv("KAI_KICAD_PYTHON"))
    parser.add_argument("--with-analysis", action="store_true")
    parser.add_argument("--with-pymupdf", action="store_true", help="install the optional AGPL PNG renderer and PDF reader")
    args = parser.parse_args()
    if not (WINDOWS or sys.platform == "linux"):
        parser.error("Setup supports Linux and Windows")
    if "#" in str(ROOT):
        parser.error("uv editable installation requires a path without '#'")
    portable = check_layout(ROOT)
    for tool in ("git", "uv"):
        if not shutil.which(tool):
            parser.error(f"Install {tool} and make it available on PATH")
    lock = json.loads((ROOT / "tools/lock.json").read_text(encoding="utf-8"))
    settings_file = ROOT / "kai.settings.json"
    settings = json.loads(settings_file.read_text(encoding="utf-8-sig")) if settings_file.exists() else {}
    folder = args.kicad_bin or Path(settings.get("kicad_bin") or
                                    (lock["kicad"]["bin_default"] if WINDOWS else "/usr/bin"))
    python = args.kicad_python or (folder / "python.exe" if WINDOWS else
                                    Path(settings.get("kicad_python") or "/usr/bin/python3"))
    scratch = ROOT / (".kai-state/tmp" if portable else ".tmp")
    reject_link(scratch)
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    if portable:
        marker = ROOT / ".kai-portable"
        if not marker.exists():
            marker.write_bytes(b"1")
        # Pin temporary files even when setup inherits another installation's environment.
        os.environ.update(TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch))
    folder, python = folder.absolute(), python.absolute()
    check_kicad(folder, python, scratch)
    os.environ.update(KAI_KICAD_BIN=str(folder), KAI_KICAD_PYTHON=str(python))
    extras = ["render-cairo"]
    if args.with_analysis:
        extras.append("analysis")
    if args.with_pymupdf:
        extras.append("render-pymupdf")
    install_happy(ROOT / "tools/kicad-happy", lock["kicad_happy"])
    interpreter = install_env(ROOT, lock["python"]["version"], extras, portable)
    settings.update(kicad_bin=str(folder), kicad_python=str(python), kicad_settings_version="10.0")
    with tempfile.NamedTemporaryFile(dir=ROOT, mode="w", encoding="utf-8", delete=False) as out:
        json.dump(settings, out, indent=2, ensure_ascii=False)
        out.write("\n")
    try:
        Path(out.name).replace(settings_file)
    finally:
        Path(out.name).unlink(missing_ok=True)
    if not WINDOWS:
        launcher = ROOT / "bin/kai"
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
        return subprocess.call([interpreter, "-I", "-B", "-X", "utf8", "-m", "kai", "doctor"], cwd=ROOT)
    return 0  # setup.ps1 handles the Windows extensions and doctor.


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"Setup failed: {error}")
