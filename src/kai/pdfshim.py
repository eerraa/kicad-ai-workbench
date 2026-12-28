"""Minimal poppler-compatible `pdftotext` / `pdfinfo` shims backed by pypdf.

kicad-happy's datasheet page selector shells out to poppler's pdftotext and
pdfinfo. Instead of registering global console scripts that could shadow a
system poppler installation, `kai` materializes private wrappers inside
`DATA_ROOT/shims/` and prepends that directory only to child process PATHs.

    python -m kai.pdfshim pdftotext [-f FIRST] [-l LAST] [-layout] FILE (-|OUTFILE)
    python -m kai.pdfshim pdfinfo FILE -> prints "Pages: N"

Cache entries are keyed by (PDF SHA-256, EXTRACTOR_VERSION, pypdf.__version__)
so extractor or dependency updates never serve stale extracted text.
The optional PyMuPDF reader never populates the pypdf cache.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

EXTRACTOR_VERSION = "kai-pdfshim/3"


def _default_cache_root() -> Path:
    from kai.core import DS_CACHE, PORTABLE
    override = os.environ.get("KAI_PDFTEXT_CACHE")
    if override and not PORTABLE:
        return Path(override)
    return DS_CACHE / ".pdftext-cache"


CACHE_ROOT = _default_cache_root()


def _pypdf_version() -> str:
    try:
        import pypdf
        return str(getattr(pypdf, "__version__", "unknown"))
    except Exception:
        return "unknown"


def _reader(path: str):
    from pypdf import PdfReader

    return PdfReader(path, strict=False)


def _file_key(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    file_sha = h.hexdigest()
    key = hashlib.sha256(f"{file_sha}|{EXTRACTOR_VERSION}|{_pypdf_version()}".encode("utf-8")).hexdigest()
    return key


class _PageCache:
    def __init__(self, path: str, layout: bool):
        self.path, self.layout = path, layout
        self.dir = CACHE_ROOT / _file_key(path)
        from kai import core, portable
        if core.PORTABLE:
            portable.ensure_private_dir(core.PORTABLE, self.dir)
        self.reader = None

    def _load(self):
        if self.reader is None:
            self.reader = _reader(self.path)
        return self.reader

    def page_count(self) -> int:
        meta = self.dir / "meta.json"
        if meta.exists():
            return json.loads(meta.read_text(encoding="utf-8"))["pages"]
        n = len(self._load().pages)
        _publish(meta, json.dumps({
            "pages": n, "file": self.path,
            "extractor_version": EXTRACTOR_VERSION, "pypdf_version": _pypdf_version(),
        }))
        return n

    def text(self, n: int) -> str:
        from pypdf.errors import DependencyError

        f = self.dir / f"{n}{'-layout' if self.layout else ''}.txt"
        if f.exists():
            return f.read_bytes().decode("utf-8")
        page = self._load().pages[n - 1]
        try:
            t = page.extract_text(extraction_mode="layout") if self.layout else page.extract_text()
        except DependencyError:
            raise
        except Exception:
            t = ""
        _publish(f, t or "")
        return t or ""


def _read_pdf(path: str, *, first: int | None = None, last: int | None = None,
              layout: bool = False) -> tuple[int, str]:
    """Return the page count and, only when first is set, the requested text."""
    from pypdf.errors import DependencyError

    def read(count, page_text):
        if first is None:
            return count, ""
        end = count if last is None else min(count, last)
        return count, "".join(page_text(n) + "\f" for n in range(first, end + 1))

    try:
        cache = _PageCache(path, layout)
        return read(cache.page_count(), cache.text)
    except DependencyError as exc:
        if layout:
            raise RuntimeError(f"{exc}. The optional PyMuPDF reader does not support -layout.") from exc
        try:
            import pymupdf
        except ImportError as missing:
            raise RuntimeError(
                f"{exc}. For PDFs that allow copying without a password, the optional PyMuPDF reader "
                "(AGPL-3.0) is available via setup.ps1 -WithPyMuPDF or setup.sh --with-pymupdf."
            ) from missing

    # Restart the entire selection with one reader, checking permissions on every open.
    with pymupdf.open(path, filetype="pdf") as doc:
        if not doc.is_pdf or doc.needs_pass or doc.is_encrypted:
            raise ValueError("PyMuPDF requires a PDF that opens without a password.")
        if not (doc.permissions & pymupdf.PDF_PERM_COPY):
            raise PermissionError("This PDF does not allow copying text.")
        return read(doc.page_count, lambda n: doc.get_page_text(n - 1))


def _new_temp(path: Path) -> Path:
    """A new, empty temp file beside `path` (mkstemp: exclusive creation prevents link write-through)."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    os.close(fd)
    return Path(tmp)


def _publish_bytes(path: Path, data: bytes, *, allow_locked_existing: bool = False) -> None:
    """Write exact bytes atomically: a new temp file, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _new_temp(path)
    try:
        tmp.write_bytes(data)
        try:
            os.replace(tmp, path)
        except PermissionError:
            if not (allow_locked_existing and path.exists()):
                raise
    finally:
        tmp.unlink(missing_ok=True)


def _publish(path: Path, text: str) -> None:
    """Write a content-addressed cache file whole: a new temp file, then os.replace."""
    _publish_bytes(path, text.encode("utf-8"), allow_locked_existing=True)


def _write(text: str, dest: str) -> None:
    if dest == "-":
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.write(text)
    else:
        out = Path(os.path.abspath(dest))
        tmp = _new_temp(out)
        try:
            with open(tmp, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(text)
            os.replace(tmp, out)
        finally:
            tmp.unlink(missing_ok=True)


def ensure_shims(shims_dir: Path, python_exe: Path) -> Path:
    """Create private pdftotext/pdfinfo launchers under `shims_dir` for child processes only.

    On Windows, prefers native PE console launchers (`kai-pdftotext.exe` / `kai-pdfinfo.exe` from
    the venv Scripts directory) copied as `pdftotext.exe` / `pdfinfo.exe` so bare-name
    `subprocess.run(["pdftotext", ...])` calls succeed without `cmd.exe` metacharacter parsing.
    """
    shims_dir = Path(shims_dir)
    shims_dir.mkdir(parents=True, exist_ok=True)
    py_path = Path(python_exe)
    py = str(py_path)
    if os.name == "nt":
        # Prefer the non-resolved venv Scripts/ dir so symlinked venv interpreters still find kai-*.exe
        scripts_dir = py_path.parent
        if not (scripts_dir / "kai-pdftotext.exe").is_file():
            scripts_dir = py_path.resolve().parent
        for name in ("pdftotext", "pdfinfo"):
            src_exe = scripts_dir / f"kai-{name}.exe"
            dst_exe = shims_dir / f"{name}.exe"
            legacy_cmd = shims_dir / f"{name}.cmd"
            if src_exe.is_file():
                data = src_exe.read_bytes()
                if not dst_exe.is_file() or dst_exe.read_bytes() != data:
                    _publish_bytes(dst_exe, data)
                if legacy_cmd.is_file():
                    legacy_cmd.unlink(missing_ok=True)
            else:
                body = f'@echo off\r\n"{py}" -I -X utf8 -m kai.pdfshim {name} %*\r\nexit /b %ERRORLEVEL%\r\n'.encode("utf-8")
                if not legacy_cmd.is_file() or legacy_cmd.read_bytes() != body:
                    _publish_bytes(legacy_cmd, body)
    else:
        for name in ("pdftotext", "pdfinfo"):
            wrapper = shims_dir / name
            body = f'#!/bin/sh\nexec {shlex.quote(py)} -I -B -X utf8 -m kai.pdfshim {name} "$@"\n'.encode("utf-8")
            if not wrapper.is_file() or wrapper.read_bytes() != body:
                _publish_bytes(wrapper, body)
                os.chmod(wrapper, 0o755)
    return shims_dir


def pdftotext_main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:] if argv is None else list(argv)
    first, last, layout = 1, None, False
    positional: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-f", "-l"):
            if i + 1 >= len(args):
                print(f"pdftotext shim: missing value for {a}", file=sys.stderr)
                return 99
            try:
                val = int(args[i + 1])
            except ValueError:
                print(f"pdftotext shim: invalid integer for {a}: {args[i + 1]!r}", file=sys.stderr)
                return 99
            if a == "-f":
                first = val
            else:
                last = val
            i += 2
            continue
        if a == "-layout":
            layout = True
        elif a in ("-q", "-nopgbrk", "-raw"):
            pass
        elif a.startswith("-") and a != "-":
            print(f"pdftotext shim: unsupported option {a}", file=sys.stderr)
            return 99
        else:
            positional.append(a)
        i += 1
    if not positional:
        print("usage: pdftotext [-f N] [-l N] [-layout] file [-|out]", file=sys.stderr)
        return 99
    if first < 1 or (last is not None and last < first):
        print(f"pdftotext shim: invalid page range -f {first} -l {last}", file=sys.stderr)
        return 99
    src = positional[0]
    dest = positional[1] if len(positional) > 1 else src.rsplit(".", 1)[0] + ".txt"
    try:
        _, text = _read_pdf(src, first=first, last=last, layout=layout)
    except Exception as exc:
        print(f"pdftotext shim: {exc}", file=sys.stderr)
        return 1
    _write(text, dest)
    return 0


def pdfinfo_main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        print("usage: pdfinfo file", file=sys.stderr)
        return 99
    try:
        pages, _ = _read_pdf(args[-1])
    except Exception as exc:
        print(f"pdfinfo shim: {exc}", file=sys.stderr)
        return 1
    print(f"Pages:          {pages}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args or args[0] not in ("pdftotext", "pdfinfo"):
        print("usage: python -m kai.pdfshim <pdftotext|pdfinfo> [args...]", file=sys.stderr)
        return 99
    cmd, rest = args[0], args[1:]
    return pdftotext_main(rest) if cmd == "pdftotext" else pdfinfo_main(rest)


if __name__ == "__main__":
    raise SystemExit(main())
