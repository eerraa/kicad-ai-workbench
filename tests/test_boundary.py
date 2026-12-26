"""Write boundary: tool temp folders, datasheet links and caches (synthetic fixtures).

Tests that start Java or kicad-cli skip when the tool is not installed.
"""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WB / "src"))
from kai import core, lifecycle, schematic  # noqa: E402
from kai import run as run_module  # noqa: E402
from kai.run import Run  # noqa: E402

SCH = ('(kicad_sch (version 20250114) (generator "eeschema") (generator_version "9.0") '
       '(uuid "e63e39d7-6ac0-4ffd-8aa3-1841a4541b55") (paper "A4") (lib_symbols) '
       '(sheet_instances (path "/" (page "1"))))\n')
PCB = ('(kicad_pcb (version 20241229) (generator "pcbnew") (generator_version "9.0") '
       '(general (thickness 1.6) (legacy_teardrops no)) (paper "A4") '
       '(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user)) (setup (pad_to_mask_clearance 0)) '
       '(net 0 "") (gr_rect (start 0 0) (end 10 10) (stroke (width 0.1) (type default)) (fill no) '
       '(layer "Edge.Cuts") (uuid "11111111-1111-1111-1111-111111111111")))\n')


def make_run(path: Path, **meta) -> Path:
    (path / "work" / "p").mkdir(parents=True)
    (path / "scratch").mkdir()
    (path / "run.json").write_text(json.dumps({"project_rel_dir": "p", "project_name": "p",
                                               "copied_dirs": ["p"], **meta}))
    return path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def text_pdf(text: str) -> bytes:
    """A one-page PDF showing `text` in Helvetica."""
    stream = f"BT /F1 12 Tf 10 50 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 100] /Resources << /Font << /F1 4 0 R >> >> "
            b"/Contents 5 0 R >>", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def junction(link: Path, target: Path) -> None:
    """Directory junction on Windows (no privilege needed), directory symlink elsewhere."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class TempCase(unittest.TestCase):
    """Fresh temp folder whose runs/ is the runs folder Run accepts; the active run is restored afterwards."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name).resolve()
        self.addCleanup(core.set_active_run, core._active_run)
        core.set_active_run(None)
        p = mock.patch.object(run_module, "RUNS", self.tmp / "runs")
        p.start()
        self.addCleanup(p.stop)


# --------------------------------------------------------------------------
# kai subprocesses: TEMP/TMP/TMPDIR and KiCad's cache home
# --------------------------------------------------------------------------

class ToolTempTest(TempCase):
    def setUp(self):
        super().setUp()
        self.sentinel = self.tmp / "system-temp"  # stands in for the system temp folder kai inherits
        self.sentinel.mkdir()
        p = mock.patch.dict(os.environ, {"TEMP": str(self.sentinel), "TMP": str(self.sentinel),
                                         "TMPDIR": str(self.sentinel)})
        p.start()
        self.addCleanup(p.stop)

    def temp_vars(self, env):
        return {k: env[k] for k in ("TEMP", "TMP", "TMPDIR")}

    def test_without_a_run_tools_use_workbench_tmp(self):
        root = self.tmp / "wb" / ".tmp"
        with mock.patch.object(core, "TMP_ROOT", root):
            env = core.tool_env()
        self.assertEqual(self.temp_vars(env), dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(root)))
        self.assertTrue(root.is_dir())  # created on demand
        self.assertTrue(core.inside(core.TMP_ROOT, core.DATA_ROOT))
        self.assertEqual(env["KICAD_CACHE_HOME"], str(core.KICAD_CACHE_HOME))
        self.assertTrue(core.inside(core.KICAD_CACHE_HOME, core.DATA_ROOT))

    def test_constructing_a_run_makes_its_tmp_the_tool_temp(self):
        run = Run(make_run(self.tmp / "runs" / "r1"))
        env = core.tool_env()
        self.assertEqual(self.temp_vars(env), dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(run.path / "tmp")))
        self.assertTrue((run.path / "tmp").is_dir())
        self.assertEqual(core.tool_env({"TEMP": "x"})["TEMP"], "x")  # explicit extras still win

    def test_python_child_writes_temp_files_into_the_run(self):
        run = Run(make_run(self.tmp / "runs" / "r1"))
        rc, out, err, _ = core.run_cmd([sys.executable, "-c",
                                        "import os, tempfile; fd, p = tempfile.mkstemp(); os.close(fd); print(p)"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(Path(out.strip()).parent, run.path / "tmp")
        self.assertEqual(list(self.sentinel.iterdir()), [])

    @unittest.skipUnless(Path(core.JAVA).is_file(), "no Java runtime")
    def test_java_tmpdir_and_hsperfdata_follow_the_run(self):
        run = Run(make_run(self.tmp / "runs" / "r1"))
        rc, out, err, _ = core.run_cmd([core.JAVA, "-XshowSettings:properties", "-version"], timeout=120)
        self.assertEqual(rc, 0, err)
        tmpdir = re.search(r"java\.io\.tmpdir = (.+)", err + out).group(1).strip()
        self.assertEqual(Path(tmpdir), run.path / "tmp")
        if sys.platform == "linux":
            rc, flags, err, _ = core.run_cmd([core.JAVA, "-XX:+PrintFlagsFinal", "-version"])
            self.assertEqual(rc, 0, err)
            self.assertRegex(flags, r"UsePerfData\s*:?=\s*false")
        else:
            self.assertTrue(any(p.name.startswith("hsperfdata_") for p in (run.path / "tmp").iterdir()))
        self.assertEqual(list(self.sentinel.iterdir()), [])

    @unittest.skipUnless(core.KICAD_CLI.is_file(), "no kicad-cli")
    def test_kicad_cli_keeps_temp_and_cache_in_the_workbench(self):
        run = Run(make_run(self.tmp / "runs" / "r1"))
        p = run.path / "work" / "p"
        (p / "p.kicad_sch").write_text(SCH)
        (p / "p.kicad_pcb").write_text(PCB)
        cache = self.tmp / "kicad-cache"
        with mock.patch.object(core, "KICAD_CACHE_HOME", cache):
            for cmd in (["sch", "erc", "--format", "json", "--output", run.path / "erc.json", p / "p.kicad_sch"],
                        ["pcb", "render", "--width", "64", "--height", "64", "--output", run.path / "r.png",
                         p / "p.kicad_pcb"]):
                rc, out, err, _ = core.run_cmd([core.KICAD_CLI, *cmd], timeout=300)
                self.assertEqual(rc, 0, out + err)
        self.assertTrue((run.path / "erc.json").exists() and (run.path / "r.png").exists())
        self.assertEqual(list(self.sentinel.iterdir()), [])
        self.assertNotEqual(list((run.path / "tmp").iterdir()), [])  # kicad-cli's temp files went here
        self.assertNotEqual(list(cache.rglob("*")), [])  # the 3D renderer's cache honours KICAD_CACHE_HOME



# --------------------------------------------------------------------------
# core deletion primitives: other hard links keep read-only, links are never followed
# --------------------------------------------------------------------------

def writable(p: Path) -> bool:
    return bool(os.stat(p).st_mode & stat.S_IWRITE)


def tree_state(root: Path) -> dict:
    """Every entry below `root` (a tree without links): file bytes and writability."""
    return {str(p.relative_to(root)): (p.read_bytes(), writable(p)) if p.is_file() else "dir"
            for p in sorted(root.rglob("*"))}


def unsupported_on_this_volume(real):
    """Wrap a core Win32 call so its extended variant reports ERROR_NOT_SUPPORTED (FAT, some shares)."""
    plain_delete_too = real.__name__ == "_win_mark_delete"

    def call(*args):
        if plain_delete_too and not args[1]:  # FileDispositionInfo without flags still works
            return real(*args)
        return 50
    return call


class SharedLinkCase(TempCase):
    """A cache file with hard links from two runs and an archive, all read-only through the shared flag."""

    def setUp(self):
        super().setUp()
        self.cache = self.tmp / "datasheets" / "A.pdf"
        self.run1 = self.tmp / "runs" / "r1" / "ds" / "A.pdf"
        self.run2 = self.tmp / "runs" / "r2" / "ds" / "A.pdf"
        self.archive = self.tmp / "archive" / "r0" / "A.pdf"
        for p in (self.cache, self.run1, self.run2, self.archive):
            p.parent.mkdir(parents=True)
        self.cache.write_bytes(b"%PDF old")
        for p in (self.run1, self.run2, self.archive):
            os.link(self.cache, p)
        self.cache.chmod(stat.S_IREAD)

    def assert_others_read_only(self, *names, content=b"%PDF old", links=None):
        for p in names:
            self.assertFalse(writable(p), p)
            self.assertEqual(p.read_bytes(), content, p)
            with self.assertRaises(PermissionError):
                open(p, "ab").close()
        if links is not None:
            self.assertEqual(os.stat(names[0]).st_nlink, links)


class RemoveFileTest(SharedLinkCase):
    def test_deleting_a_run_link_leaves_the_other_links_read_only(self):
        core.remove_file(self.run1)
        self.assertFalse(os.path.lexists(self.run1))
        self.assert_others_read_only(self.cache, self.run2, self.archive, links=3)

    @unittest.skipUnless(os.name == "nt", "Windows volume fallback")
    def test_fallback_without_the_extended_call_restores_read_only_through_another_link(self):
        with mock.patch.object(core, "_win_mark_delete", unsupported_on_this_volume(core._win_mark_delete)):
            core.remove_file(self.run1)
            core.remove_file(self.cache)  # the cache name itself: a run keeps the file read-only
        self.assertFalse(os.path.lexists(self.run1) or os.path.lexists(self.cache))
        self.assert_others_read_only(self.run2, self.archive, links=2)

    def test_links_and_junctions_are_removed_as_entries(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_bytes(b"k")
        (outside / "keep.txt").chmod(stat.S_IREAD)
        before = tree_state(outside)
        j = self.tmp / "j"
        junction(j, outside)
        core.remove_file(j)
        self.assertFalse(os.path.lexists(j))
        self.assertEqual(tree_state(outside), before)
        with self.assertRaises(IsADirectoryError):
            core.remove_file(outside)
        with self.assertRaises(FileNotFoundError):
            core.remove_file(self.tmp / "missing")


class ReplaceFileTest(SharedLinkCase):
    def replace(self):
        new = self.run1.with_name("A.pdf.new")
        new.write_bytes(b"%PDF new")
        core.replace_file(new, self.run1)
        self.assertFalse(new.exists())
        self.assertEqual(self.run1.read_bytes(), b"%PDF new")
        self.assertEqual(os.stat(self.run1).st_nlink, 1)
        self.assert_others_read_only(self.cache, self.run2, self.archive, links=3)

    def test_replaces_a_read_only_shared_link_without_touching_the_others(self):
        self.replace()

    @unittest.skipUnless(os.name == "nt", "Windows volume fallback")
    def test_fallback_without_the_extended_call(self):
        with mock.patch.object(core, "_win_rename", unsupported_on_this_volume(core._win_rename)):
            self.replace()


class RemoveTreeTest(SharedLinkCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "root"
        self.t = self.root / "t"
        (self.t / "sub").mkdir(parents=True)
        (self.t / "a.txt").write_bytes(b"a")
        (self.t / "a.txt").chmod(stat.S_IREAD)
        os.link(self.cache, self.t / "sub" / "A.pdf")
        (self.t / "run.json").write_text("{}")
        self.outside = self.tmp / "outside"
        (self.outside / "deep").mkdir(parents=True)
        (self.outside / "deep" / "x.txt").write_bytes(b"x")
        (self.outside / "deep" / "x.txt").chmod(stat.S_IREAD)
        junction(self.t / "sub" / "esc", self.outside)
        self.before = tree_state(self.outside)

    def test_removes_the_tree_without_following_links(self):
        core.remove_tree(self.t, self.root, last=("run.json",))
        self.assertFalse(os.path.lexists(self.t))
        self.assertTrue(self.root.is_dir())
        self.assertEqual(tree_state(self.outside), self.before)
        self.assert_others_read_only(self.cache, self.run1, self.run2, self.archive, links=4)

    def test_the_root_itself_may_be_reached_through_a_junction(self):
        jroot = self.tmp / "jroot"
        junction(jroot, self.root)
        (self.root / "u").mkdir()
        core.remove_tree(jroot / "t", jroot, last=("run.json",))
        core.remove_tree(self.root / "u", jroot)  # the real form of a path below the root
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(os.path.lexists(jroot))
        self.assertEqual(tree_state(self.outside), self.before)

    @unittest.skipUnless(os.name == "nt", "an open file blocks deletion only on Windows")
    def test_errors_are_raised_and_last_names_survive_them(self):
        with open(self.t / "sub" / "busy.txt", "w") as fh:  # opened without FILE_SHARE_DELETE
            fh.write("busy")
            with self.assertRaises(PermissionError):
                core.remove_tree(self.t, self.root, last=("run.json",))
        self.assertTrue((self.t / "run.json").exists())
        self.assertEqual(tree_state(self.outside), self.before)
        self.assert_others_read_only(self.cache, self.run1, self.run2, self.archive)

    def test_refuses_links_paths_outside_and_the_root(self):
        junction(self.root / "j", self.outside)
        junction(self.root / "jt", self.t)
        (self.root / "f.txt").write_text("f")
        for path, root in ((self.root / "j", self.root), (self.root / "j" / "deep", self.root),
                           (self.root / "jt" / "sub", self.root), (self.root / "f.txt", self.root),
                           (self.root, self.root), (self.outside / "deep", self.root),
                           (self.t / "sub", self.t / "sub" / "esc")):
            with self.assertRaises(ValueError, msg=str(path)):
                core.remove_tree(path, root)
        for bad in ("../x", "sub/A.pdf", "..", ""):
            with self.assertRaises(ValueError, msg=bad):
                core.remove_tree(self.t, self.root, last=(bad,))
        self.assertEqual(tree_state(self.outside), self.before)
        self.assertTrue((self.t / "sub" / "A.pdf").exists() and (self.t / "a.txt").exists())
        self.assertTrue(os.path.lexists(self.root / "j") and os.path.lexists(self.root / "jt"))


# --------------------------------------------------------------------------
# reparse points that are not name surrogates (cloud placeholders, dedup,
# AppExecLink) are ordinary files and directories; only name surrogates are links
# --------------------------------------------------------------------------

TAG_MOUNT_POINT, TAG_LX_SYMLINK = 0xA0000003, 0xA000001D  # name surrogates
TAG_DEDUP, TAG_APPEXECLINK, TAG_HSM, TAG_CLOUD_6 = 0x80000013, 0x8000001B, 0xC0000004, 0x9000601A


def set_reparse_tag(path: Path, tag: int) -> None:
    """Put the Microsoft reparse tag `tag` with dummy data on `path` (FSCTL_SET_REPARSE_POINT; no privilege
    needed for these tags). No filter serves them here, so any open that processes the reparse point fails."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    k.DeviceIoControl.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID)
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    # GENERIC_WRITE, share all, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS
    h = k.CreateFileW(str(path), 0x40000000, 7, None, 3, 0x00200000 | 0x02000000, None)
    if h is None or h == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        raw = struct.pack("<IHH", tag, 8, 0) + b"kai-test"  # REPARSE_DATA_BUFFER, generic form
        buf, n = ctypes.create_string_buffer(raw, len(raw)), wintypes.DWORD()
        if not k.DeviceIoControl(h, 0x000900A4, buf, len(raw), None, 0, ctypes.byref(n), None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k.CloseHandle(h)


@contextlib.contextmanager
def reported_as_reparse(tags: dict):
    """os.lstat reports each path in `tags` as a reparse point with that tag, the way Python reports a
    OneDrive placeholder: tag 0 when it opened the entry through its filter, else the entry's own tag."""
    real = os.lstat
    by_path = {os.path.normcase(os.path.abspath(p)): tag for p, tag in tags.items()}

    def lstat(path, *args, **kwargs):
        st = real(path, *args, **kwargs)
        tag = by_path.get(os.path.normcase(os.path.abspath(os.fspath(path))))
        if tag is None:
            return st
        fields = {n: getattr(st, n) for n in dir(st) if n.startswith("st_")}
        fields.update(st_file_attributes=st.st_file_attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT,
                      st_reparse_tag=tag)
        return os.stat_result(tuple(st), fields)

    with mock.patch("os.lstat", lstat):
        yield


@unittest.skipUnless(os.name == "nt", "reparse tags are a Windows file system feature")
class NonSurrogateReparseTest(TempCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "root"
        self.t = self.root / "t"
        self.t.mkdir(parents=True)
        self.keep = self.tmp / "keep"
        self.keep.mkdir()

    def tagged(self, p: Path, tag: int) -> Path:
        if not p.exists():
            p.write_bytes(b"data")
        set_reparse_tag(p, tag)
        st = os.lstat(p)  # the fixture is a reparse point as Python sees it
        self.assertTrue(st.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, p)
        self.assertEqual(st.st_reparse_tag, tag, p)
        return p

    def assert_read_only(self, p: Path):
        self.assertTrue(os.lstat(p).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY, p)

    def test_reparse_files_are_ordinary_files_and_deleting_never_reads_them(self):
        files = [self.tagged(self.t / f"{tag:x}.bin", tag) for tag in (TAG_DEDUP, TAG_APPEXECLINK, TAG_HSM)]
        os.link(files[0], self.keep / "shared.bin")  # dedup files can have hard links
        for p in files:
            p.chmod(stat.S_IREAD)
        skipped = []
        self.assertEqual(sorted(run_module._walk(self.t, skipped)), sorted(files))  # the copy walk takes them
        self.assertEqual(skipped, [])
        for p in files:
            self.assertFalse(core.is_link(p), p)
            self.assertTrue(core.inside_unlinked(p, self.root), p)
            with self.assertRaises(OSError):  # no filter serves the data: reading through the tag fails
                p.read_bytes()
        # So these deletions succeed only because they never process the reparse point:
        # with a real filter they would trigger no download or recall either.
        core.remove_file(files[1])
        core.remove_tree(self.t, self.root)
        self.assertFalse(os.path.lexists(self.t))
        st = os.lstat(self.keep / "shared.bin")
        self.assertEqual((st.st_nlink, st.st_reparse_tag), (1, TAG_DEDUP))
        self.assert_read_only(self.keep / "shared.bin")

    def test_reparse_directory_is_a_real_directory(self):
        d = self.keep / "dedup-dir"
        d.mkdir()
        self.tagged(d, TAG_DEDUP)  # these tags go on empty directories only
        self.addCleanup(os.rmdir, d)
        self.assertTrue(d.is_dir())
        self.assertFalse(core.is_link(d))
        self.assertTrue(core.inside_unlinked(d / "child.txt", self.keep))
        with self.assertRaises(IsADirectoryError):
            core.remove_file(d)

    def test_fallback_keeps_a_reparse_file_s_other_links_read_only(self):
        for name, patch in (("_win_mark_delete", lambda p: core.remove_file(p)),
                            ("_win_rename", lambda p: (p.with_name("new").write_bytes(b"new"),
                                                       core.replace_file(p.with_name("new"), p)))):
            with self.subTest(name):
                p = self.tagged(self.t / f"{name}.bin", TAG_DEDUP)
                other = self.keep / f"{name}.bin"
                os.link(p, other)
                p.chmod(stat.S_IREAD)
                with mock.patch.object(core, name, unsupported_on_this_volume(getattr(core, name))):
                    patch(p)
                self.assertEqual(os.lstat(other).st_nlink, 1)
                self.assert_read_only(other)

    def test_name_surrogates_stay_links(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "x.txt").write_bytes(b"x")
        before = tree_state(outside)
        j = self.t / "j"
        junction(j, outside)
        lx = self.tagged(self.t / "lx", TAG_LX_SYMLINK)
        lxdir = self.t / "lxdir"
        lxdir.mkdir()
        self.tagged(lxdir, TAG_LX_SYMLINK)
        skipped = []
        self.assertEqual(list(run_module._walk(self.t, skipped)), [])
        self.assertEqual(sorted(skipped), sorted([j, lx, lxdir]))
        for p in (j, lx, lxdir):
            self.assertTrue(core.is_link(p), p)
        self.assertFalse(core.inside_unlinked(j / "x.txt", self.root))
        for p in (j, lxdir):
            with self.assertRaises(ValueError):
                core.remove_tree(p, self.root)
        core.remove_tree(self.t, self.root)  # lxdir cannot be opened as a directory: removed as an entry
        self.assertFalse(os.path.lexists(self.t))
        self.assertEqual(tree_state(outside), before)

    def test_placeholder_directories_are_walked_copied_and_deleted(self):
        src = self.root / "src"
        lib = src / "lib"  # e.g. a OneDrive folder holding a library
        (lib / "deep").mkdir(parents=True)
        (lib / "deep" / "a.kicad_sym").write_text("sym")
        (src / "p.kicad_pcb").write_text("pcb")
        placeholders = {lib: TAG_CLOUD_6, lib / "deep": 0, src / "p.kicad_pcb": TAG_CLOUD_6,
                        lib / "deep" / "a.kicad_sym": 0}
        with reported_as_reparse({lib: TAG_MOUNT_POINT}):  # the same folder as a junction: a link
            self.assertTrue(core.is_link(lib))
            skipped = []
            run_module._copy_tree(src, self.tmp / "as-link", skipped=skipped)
            self.assertEqual(skipped, [lib])
            with self.assertRaises(ValueError):
                core.remove_tree(lib, self.root)
        with reported_as_reparse(placeholders):
            for p in placeholders:
                self.assertFalse(core.is_link(p), p)
            skipped = []
            run_module._copy_tree(src, self.tmp / "copy", skipped=skipped)
            self.assertEqual(skipped, [])
            self.assertEqual((self.tmp / "copy" / "lib" / "deep" / "a.kicad_sym").read_text(), "sym")
            self.assertEqual((self.tmp / "copy" / "p.kicad_pcb").read_text(), "pcb")
            with self.assertRaises(IsADirectoryError):
                core.remove_file(lib)
            core.remove_file(src / "p.kicad_pcb")
            core.remove_tree(lib, self.root)
            self.assertFalse(os.path.lexists(lib))
            core.remove_tree(src, self.root)
        self.assertFalse(os.path.lexists(src))


# --------------------------------------------------------------------------
# strict ERC scratch copy: a real directory inside the run, or nothing happens
# --------------------------------------------------------------------------

class StrictCopyTest(TempCase):
    def setUp(self):
        super().setUp()
        self.run_dir = make_run(self.tmp / "runs" / "r1")
        work = self.run_dir / "work" / "p"
        (work / "p.kicad_pro").write_text(json.dumps({"erc": {"rule_severities": {"x": "ignore"}}}))
        (work / "p.kicad_sch").write_text(SCH)
        self.outside = self.tmp / "outside"
        (self.outside / "strict-work" / "p").mkdir(parents=True)
        for name in ("p.kicad_pro", "keep.txt"):
            (self.outside / "strict-work" / "p" / name).write_text("theirs")
            (self.outside / "strict-work" / "p" / name).chmod(stat.S_IREAD)
        self.before = tree_state(self.outside)
        self.run = Run(self.run_dir)

    def refused(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as err:
            schematic._strict_copy(self.run, "work")
        self.assertIn("strict ERC copy refused", err.getvalue())
        self.assertEqual(tree_state(self.outside), self.before)  # nothing deleted, written or chmodded

    def test_a_junction_at_scratch_is_refused(self):
        (self.run_dir / "scratch").rmdir()
        junction(self.run_dir / "scratch", self.outside)
        self.refused()
        for name in ("keep.txt", "p.kicad_pro"):
            (self.outside / "strict-work" / "p" / name).chmod(stat.S_IWRITE | stat.S_IREAD)
            os.remove(self.outside / "strict-work" / "p" / name)
        (self.outside / "strict-work" / "p").rmdir()
        (self.outside / "strict-work").rmdir()
        self.before = tree_state(self.outside)
        self.refused()  # also when there is no strict copy yet: nothing is created through it

    def test_a_junction_at_the_strict_copy_is_refused(self):
        junction(self.run_dir / "scratch" / "strict-work", self.outside / "strict-work")
        self.refused()
        self.assertTrue(os.path.lexists(self.run_dir / "scratch" / "strict-work"))

    def test_an_old_copy_goes_without_following_its_links(self):
        cache = self.tmp / "datasheets" / "A.pdf"
        cache.parent.mkdir()
        cache.write_bytes(b"%PDF")
        old = self.run_dir / "scratch" / "strict-work" / "p"
        old.mkdir(parents=True)
        os.link(cache, old / "A.pdf")
        cache.chmod(stat.S_IREAD)
        (old / "p.kicad_sch").write_text("old")
        (old / "p.kicad_sch").chmod(stat.S_IREAD)
        junction(old / "esc", self.outside)
        sc = schematic._strict_copy(self.run, "work")
        self.assertEqual(sc["raised"], sorted(["x", *schematic.ERC_IGNORED_BY_DEFAULT]))
        self.assertEqual(sorted(p.name for p in old.iterdir()), ["p.kicad_pro", "p.kicad_sch"])
        self.assertEqual(tree_state(self.outside), self.before)
        self.assertEqual((os.stat(cache).st_nlink, writable(cache)), (1, False))

    def test_null_and_non_object_sections_read_as_empty(self):
        src = self.run_dir / "work" / "p" / "p.kicad_pro"
        copy = self.run_dir / "scratch" / "strict-work" / "p" / "p.kicad_pro"
        for pro, raised, keep in (
                (None, [], {}), ([1, 2], [], {}), ("text", [], {}),
                ({"erc": None}, [], {}), ({"erc": [], "board": {"a": 1}}, [], {"board": {"a": 1}}),
                ({"erc": {"rule_severities": None, "erc_exclusions": []}}, [], {}),
                ({"erc": {"rule_severities": "ignore"}}, [], {}),
                ({"erc": {"rule_severities": {"a": "ignore", "b": None, "c": "error"}}}, ["a"], {})):
            with self.subTest(pro=pro):
                src.write_text(json.dumps(pro))
                before = src.read_bytes()
                sc = schematic._strict_copy(self.run, "work")
                raised = sorted([*raised, *schematic.ERC_IGNORED_BY_DEFAULT])
                self.assertEqual(sc["raised"], raised)
                got = json.loads(copy.read_text())
                sev = got["erc"]["rule_severities"]
                self.assertIsInstance(sev, dict)
                self.assertTrue(all(sev[k] == "warning" for k in raised))
                self.assertNotIn("ignore", sev.values())
                for k, v in keep.items():
                    self.assertEqual(got[k], v)
                if isinstance(pro, dict) and isinstance(pro["erc"], dict):
                    self.assertEqual(got["erc"].get("erc_exclusions"), pro["erc"].get("erc_exclusions"))
                self.assertEqual(src.read_bytes(), before)  # the run's own project is never changed


# --------------------------------------------------------------------------
# datasheets: hard links into the run, read-only, never written in place
# --------------------------------------------------------------------------

class DatasheetLinkTest(TempCase):
    def setUp(self):
        super().setUp()
        self.cache = self.tmp / "datasheets"
        self.cache.mkdir()
        self.src = self.cache / "ABC-1.pdf"
        self.src.write_bytes(b"%PDF-1.7 cached")
        self.digest = sha(self.src)
        self.ds = self.tmp / "run-ds"
        self.ds.mkdir()

    def assert_read_only(self, p: Path):
        self.assertFalse(p.stat().st_mode & stat.S_IWRITE)
        with self.assertRaises(PermissionError):
            open(p, "ab").close()

    def test_link_is_shared_read_only_and_idempotent(self):
        dst = self.ds / "ABC-1.pdf"
        self.assertEqual(schematic._link_datasheet(self.src, dst), "link")
        self.assertTrue(os.path.samefile(self.src, dst))
        self.assert_read_only(dst)
        self.assertEqual(schematic._link_datasheet(self.src, dst), "link")
        self.assertEqual((self.src.stat().st_nlink, sha(self.src)), (2, self.digest))

    def test_an_older_copy_is_replaced_by_the_link(self):
        dst = self.ds / "ABC-1.pdf"
        dst.write_bytes(b"%PDF old copy")
        dst.chmod(stat.S_IREAD)
        self.assertEqual(schematic._link_datasheet(self.src, dst), "link")
        self.assertTrue(os.path.samefile(self.src, dst))

    def test_copy_fallback_when_linking_fails(self):
        dst = self.ds / "ABC-1.pdf"
        with mock.patch.object(schematic.os, "link", side_effect=OSError("cross-device")):
            self.assertEqual(schematic._link_datasheet(self.src, dst), "copy")
        self.assertFalse(os.path.samefile(self.src, dst))
        self.assertEqual(sha(dst), self.digest)
        self.assert_read_only(dst)
        self.assertTrue(self.src.stat().st_mode & stat.S_IWRITE)  # the cache file is left as it was

    def refresh(self, data=b"%PDF-1.7 new revision"):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.side_effect = [data, b""]
        resp.__enter__.return_value.geturl.return_value = "https://example.invalid/a.pdf"
        opener = mock.MagicMock()
        opener.open.return_value = resp
        public_dns = lambda host, port, type=0: [(2, 1, 0, "", ("93.184.216.34", 443))]
        with mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertTrue(schematic._fetch_pdf("https://example.invalid/a.pdf", self.src, resolver=public_dns)["ok"])

    def test_refresh_replaces_the_cache_file_instead_of_writing_it(self):
        run_copy = self.ds / "ABC-1.pdf"
        schematic._link_datasheet(self.src, run_copy)
        self.refresh()
        self.assertEqual(self.src.read_bytes(), b"%PDF-1.7 new revision")
        self.assertEqual(sha(run_copy), self.digest)  # the run keeps the revision it cited
        self.assertEqual([p.name for p in self.cache.iterdir()], ["ABC-1.pdf"])  # no .part left behind
        self.assertEqual(schematic._link_datasheet(self.src, run_copy), "link")  # relinked to the new file
        self.assertEqual(run_copy.read_bytes(), b"%PDF-1.7 new revision")

    def test_refresh_and_relink_leave_other_runs_and_archives_read_only(self):
        run1 = self.ds / "ABC-1.pdf"
        others = [self.tmp / "r2" / "ABC-1.pdf", self.tmp / "archive" / "r0" / "ABC-1.pdf"]
        schematic._link_datasheet(self.src, run1)  # makes the shared file read-only
        for p in others:
            p.parent.mkdir(parents=True)
            os.link(self.src, p)
        self.refresh()
        for p in [run1, *others]:
            self.assert_read_only(p)
            self.assertEqual(sha(p), self.digest)
        self.assertEqual(schematic._link_datasheet(self.src, run1), "link")
        self.assertEqual(run1.read_bytes(), b"%PDF-1.7 new revision")
        self.assert_read_only(self.src)
        for p in others:  # the old revision: still read-only for the run and the archive that cite it
            self.assert_read_only(p)
            self.assertEqual((sha(p), os.stat(p).st_nlink), (self.digest, 2))

    def test_relinking_away_from_another_cache_file_leaves_it_read_only(self):
        other = self.cache / "OTHER.pdf"
        other.write_bytes(b"%PDF other part")
        dst = self.ds / "ABC-1.pdf"
        schematic._link_datasheet(other, dst)  # e.g. the MPN's file name changed in the cache manifest
        self.assertEqual(schematic._link_datasheet(self.src, dst), "link")
        self.assertTrue(os.path.samefile(self.src, dst))
        self.assert_read_only(other)
        self.assertEqual((other.read_bytes(), other.stat().st_nlink), (b"%PDF other part", 1))

    def test_refresh_leaves_other_processes_part_files_alone(self):
        foreign = [self.cache / "ABC-1.pdf.part", self.cache / f"ABC-1.pdf.{os.getpid() + 1}.part"]
        for p in foreign:
            p.write_bytes(b"in flight")
            p.chmod(stat.S_IREAD)
        self.refresh()
        self.assertEqual(self.src.read_bytes(), b"%PDF-1.7 new revision")
        self.assertEqual(sorted(p.name for p in self.cache.iterdir()), sorted(["ABC-1.pdf", *(p.name for p in foreign)]))
        for p in foreign:
            self.assertEqual(p.read_bytes(), b"in flight")
            self.assert_read_only(p)


class DatasheetCommandTest(TempCase):
    def setUp(self):
        super().setUp()
        self.cache = self.tmp / "datasheets"
        self.cache.mkdir()
        (self.cache / "ABC-1.pdf").write_bytes(b"%PDF-1.7 cached")
        (self.cache / "manifest.json").write_text(json.dumps({"components": {
            "ABC-1": {"file": "ABC-1.pdf", "source": "https://example.invalid", "sha256": "x", "pages": 1}}}))
        self.before = self.cache_state()
        self.run_dir = make_run(self.tmp / "runs" / "r1")
        (self.run_dir / "reports").mkdir()
        comps = [{"ref": "U1", "mpn": "ABC-1", "dnp": False, "datasheet": "~"},
                 {"ref": "U2", "mpn": "XYZ", "dnp": False, "datasheet": "~"}]
        (self.run_dir / "reports" / "netlist-work.parsed.json").write_text(json.dumps({"components": comps,
                                                                                         "nets": []}))
        for p in (mock.patch.object(schematic, "DS_CACHE", self.cache),
                  mock.patch.object(schematic, "run_netlist", lambda run, target: None)):
            p.start()
            self.addCleanup(p.stop)

    def cache_state(self):
        """PDF hashes plus the parsed manifest (the command re-serialises it unchanged)."""
        return ({p.name: sha(p) for p in self.cache.glob("*.pdf")},
                json.loads((self.cache / "manifest.json").read_text()), sorted(p.name for p in self.cache.iterdir()))

    def test_datasheets_are_hard_linked_and_the_cache_is_unchanged(self):
        with mock.patch.object(schematic, "print_json") as out:
            self.assertEqual(schematic.cmd_datasheets(argparse.Namespace(run=str(self.run_dir), refs=None,
                                                                         refresh=False)), 0)
        shown = out.call_args.args[0]
        self.assertEqual((shown["hard_linked"], shown["copied"], shown["missing"]), (1, 0, ["XYZ"]))
        linked = self.run_dir / "work" / "p" / "datasheets" / "ABC-1.pdf"
        self.assertTrue(os.path.samefile(linked, self.cache / "ABC-1.pdf"))
        self.assertFalse(linked.stat().st_mode & stat.S_IWRITE)
        self.assertEqual(self.cache_state(), self.before)
        run_manifest = json.loads((linked.parent / "manifest.json").read_text())
        self.assertEqual(run_manifest["components"]["ABC-1"]["refs"], ["U1"])

    def test_a_junction_for_the_run_datasheets_folder_is_refused(self):
        junction(self.run_dir / "work" / "p" / "datasheets", self.cache)  # would overwrite the cache manifest
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            schematic.cmd_datasheets(argparse.Namespace(run=str(self.run_dir), refs=None, refresh=False))
        self.assertEqual(self.cache_state(), self.before)

    def test_strict_erc_copy_leaves_datasheets_out(self):
        work = self.run_dir / "work" / "p"
        (work / "p.kicad_pro").write_text(json.dumps({"erc": {"rule_severities": {"single_global_label": "ignore"}}}))
        (work / "p.kicad_sch").write_text(SCH)
        (work / "datasheets").mkdir()
        schematic._link_datasheet(self.cache / "ABC-1.pdf", work / "datasheets" / "ABC-1.pdf")
        run = Run(self.run_dir)
        sc = schematic._strict_copy(run, "work")
        copy = self.run_dir / "scratch" / "strict-work" / "p"
        self.assertEqual((sc["sch"], sc["raised"]), (copy / "p.kicad_sch", sorted(schematic.ERC_IGNORED_BY_DEFAULT)))
        self.assertFalse((copy / "datasheets").exists())
        self.assertEqual(self.cache.joinpath("ABC-1.pdf").stat().st_nlink, 2)  # only the work link


# --------------------------------------------------------------------------
# pdfshim text cache
# --------------------------------------------------------------------------

class PdfshimCacheTest(unittest.TestCase):
    def load(self, env):
        with mock.patch.dict(os.environ, env):
            if not env:
                os.environ.pop("KAI_PDFTEXT_CACHE", None)
            spec = importlib.util.spec_from_file_location("pdfshim_under_test", WB / "src/kai/pdfshim.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        return mod

    def test_default_is_next_to_the_datasheet_cache(self):
        self.assertEqual(self.load({}).CACHE_ROOT, core.DS_CACHE / ".pdftext-cache")

    def test_environment_override(self):
        self.assertEqual(self.load({"KAI_PDFTEXT_CACHE": str(WB / "elsewhere")}).CACHE_ROOT, WB / "elsewhere")

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "no pypdf")
    def test_same_content_shares_one_entry_whatever_the_path(self):
        from pypdf import PdfWriter

        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        tmp = Path(t.name)

        def pdf(path, pages):
            w = PdfWriter()
            for _ in range(pages):
                w.add_blank_page(72, 72)
            with open(path, "wb") as fh:
                w.write(fh)

        cache_file = tmp / "datasheets" / "A.pdf"
        cache_file.parent.mkdir()
        pdf(cache_file, 2)
        link = tmp / "run" / "datasheets" / "A.pdf"
        link.parent.mkdir(parents=True)
        os.link(cache_file, link)  # a run's hard link
        copy = tmp / "fallback" / "A.pdf"
        copy.parent.mkdir()
        copy.write_bytes(cache_file.read_bytes())  # a copied fallback: new file, new mtime
        text_cache = tmp / "text-cache"
        mod = self.load({"KAI_PDFTEXT_CACHE": str(text_cache)})

        def pdftotext(src):
            out = tmp / "out.txt"
            with mock.patch.object(sys, "argv", ["pdftotext", "-f", "1", "-l", "2", str(src), str(out)]):
                self.assertEqual(mod.pdftotext_main(), 0)
            return out.read_text(encoding="utf-8")

        first = pdftotext(cache_file)
        with mock.patch.object(mod, "_reader", side_effect=AssertionError("PDF parsed again: cache missed")):
            for src in (link, copy):
                self.assertEqual(pdftotext(src), first)
                with mock.patch.object(sys, "argv", ["pdfinfo", str(src)]), \
                        contextlib.redirect_stdout(io.StringIO()) as shown:
                    self.assertEqual(mod.pdfinfo_main(), 0)
                self.assertRegex(shown.getvalue(), r"Pages:\s+2")
        self.assertEqual(len(list(text_cache.iterdir())), 1)
        pdf(tmp / "fallback" / "B.pdf", 1)  # different content: an entry of its own
        pdftotext(tmp / "fallback" / "B.pdf")
        self.assertEqual(len(list(text_cache.iterdir())), 2)

    @unittest.skipUnless(importlib.util.find_spec("pypdf"), "no pypdf")
    def test_an_interrupted_write_is_never_served(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        tmp = Path(t.name)
        src, out, text_cache = tmp / "T.pdf", tmp / "out.txt", tmp / "text-cache"
        src.write_bytes(text_pdf("Hello datasheet"))
        mod = self.load({"KAI_PDFTEXT_CACHE": str(text_cache)})

        def pdftotext():
            with mock.patch.object(sys, "argv", ["pdftotext", str(src), str(out)]):
                self.assertEqual(mod.pdftotext_main(), 0)
            return out.read_text(encoding="utf-8")

        real_write = Path.write_bytes

        def torn(when):
            def write_bytes(path, data, *args, **kwargs):  # half the bytes reach the disk, then the process dies
                if when(path):
                    real_write(path, data[:len(data) // 2], *args, **kwargs)
                    raise KeyboardInterrupt
                return real_write(path, data, *args, **kwargs)
            return write_bytes

        def published():
            return sorted(p.name for p in text_cache.rglob("*") if p.is_file())

        with mock.patch.object(Path, "write_bytes", torn(lambda p: True)), self.assertRaises(KeyboardInterrupt):
            pdftotext()  # dies writing meta.json
        self.assertEqual(published(), [])
        with mock.patch.object(Path, "write_bytes", torn(lambda p: ".txt" in p.name)), \
                self.assertRaises(KeyboardInterrupt):
            pdftotext()  # dies writing the page text
        self.assertEqual(published(), ["meta.json"])
        self.assertEqual(pdftotext(), "Hello datasheet\f")
        self.assertNotIn(b"\r\r\n", out.read_bytes())
        with mock.patch.object(mod, "_reader", side_effect=AssertionError("cache missed")):
            self.assertEqual(pdftotext(), "Hello datasheet\f")  # served whole from the cache
        self.assertEqual(published(), ["1.txt", "meta.json"])


if __name__ == "__main__":
    unittest.main()
