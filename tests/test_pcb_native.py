"""Native wire/process contract, with independent tiny graph expectations."""
import ctypes
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from kai import core
from kai.pcb_geodesic import (
    BackendError, BudgetExceeded, Budgets, KernelRequest, PythonBackend, geodesic, _validated_result,
)
from kai.pcb_native import NativeBackend
from kai.pcb_native.build import MsvcUnavailable, build, command, run_contained
from test_pcb_geodesic import geometry, pad, rect, spec, zone


ORTH = ((1, 0, 1.), (-1, 0, 1.), (0, 1, 1.), (0, -1, 1.))
DIAG = ((1, 1, 1.5), (1, -1, 1.5), (-1, 1, 1.5), (-1, -1, 1.5))


def request(shape=(2, 3, 4), *, steps=ORTH, transition=1.6, queue=1000):
    mask = np.ones(shape, dtype=np.bool_)
    links = np.zeros(shape[1:], dtype=np.bool_)
    links[0, 0] = True
    sources = np.array([0], dtype=np.int64)
    for array in (mask, links, sources):
        array.flags.writeable = False
    return KernelRequest(mask, links, sources, steps, transition,
                         time.monotonic() + 30, queue)


def wire(*, magic=b"KAIGEO1\0", version=1, layers=1, height=1, width=1,
         cells=1, masks=1, links=1, sources=1, steps=0, queue=10,
         seconds=30., cost=1.6, payload=b"\1\0" + struct.pack("<q", 0)):
    # Independent protocol fixture, not the adapter's serialization code.
    return struct.pack("<8sIIqqqQQQQQQdd", magic, version, 104, layers, height, width,
                       cells, masks, links, sources, steps, queue, seconds, cost) + payload


def machine_field(data):
    # Independent PE/COFF layout: e_lfanew at 0x3c, then "PE\0\0" and u16 machine.
    offset = struct.unpack_from("<I", data, 0x3c)[0] + 4
    if data[:2] != b"MZ" or data[offset - 4:offset] != b"PE\0\0":
        raise AssertionError("not a PE image")
    return offset, struct.unpack_from("<H", data, offset)[0]


class NativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        local = ROOT / "tools" / "pcb-native"
        local.mkdir(parents=True, exist_ok=True)
        cls.workspace = tempfile.TemporaryDirectory(prefix="test-", dir=local)
        cls.root = Path(cls.workspace.name).resolve()
        cls.addClassCleanup(cls.workspace.cleanup)
        try:
            cls.record = build(cls.root / "build")
        except MsvcUnavailable as exc:
            raise unittest.SkipTest(f"native geodesic tests require MSVC x64: {exc}") from exc
        cls.metadata = json.loads(cls.record.read_text(encoding="utf-8"))
        cls.binary = Path(cls.metadata["binary"]["path"])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="case-", dir=self.root)
        self.addCleanup(self.folder.cleanup)
        self.run = SimpleNamespace(path=Path(self.folder.name), kind="project")
        self.work = self.run.path / "native-work"
        self.work.mkdir()
        self.spec = self.native_spec(self.record)
        self.backend = self.native(self.record)

    @staticmethod
    def native_spec(path):
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "0" * 64
        return {"name": "native", "build_record": str(path), "build_record_sha256": digest}

    def native(self, path):
        return NativeBackend(path, record_sha256=self.native_spec(path)["build_record_sha256"],
                             work=self.work)

    def copy_build(self, binary=None, **changes):
        """Consistent relocated build record, optionally over other binary bytes."""
        folder = Path(tempfile.mkdtemp(prefix="build-", dir=self.run.path))
        path = folder / self.binary.name
        path.write_bytes(self.binary.read_bytes() if binary is None else binary)
        record = {**self.metadata, **changes,
                  "binary": {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
                  "command": command(self.metadata["compiler"]["path"],
                                     self.metadata["source"]["path"], path)}
        (folder / "provenance.json").write_text(json.dumps(record), encoding="utf-8")
        return folder / "provenance.json", path

    def raw(self, data):
        inp, out = self.run.path / "input", self.run.path / "output"
        inp.write_bytes(data)
        result = subprocess.run([str(self.binary), str(inp), str(out)],
                                capture_output=True, timeout=10)
        return result.returncode, result.stderr.decode("utf-8", errors="replace")

    def test_protocol_rejects_malformed_inputs_before_solving(self):
        cases = {
            "bad magic": wire(magic=b"BADMAGIC"),
            "unknown version": wire(version=2),
            "short header": wire()[:20],
            "truncated": wire()[:-1],
            "trailing": wire() + b"x",
            "negative height": wire(height=-1),
            "negative width": wire(width=-1),
            "oversized": wire(height=100_000_000),
            "multiply overflow": wire(height=2**62, width=2**62),
            "zero layers": wire(layers=0),
            "inconsistent cells": wire(cells=2),
            "inconsistent mask": wire(masks=2),
            "inconsistent links": wire(links=2),
            "bad source": wire(payload=b"\1\0" + struct.pack("<q", -1)),
            "unoccupied source": wire(payload=b"\0\0" + struct.pack("<q", 0)),
            "bad bool": wire(payload=b"\2\0" + struct.pack("<q", 0)),
            "nan cost": wire(cost=math.nan),
            "negative cost": wire(cost=-1),
            "nan deadline": wire(seconds=math.nan),
            "too many steps": wire(steps=9),
            "bad step": wire(steps=1, payload=struct.pack("<iid", 2, 0, 1.) + b"\1\0" + struct.pack("<q", 0)),
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                rc, error = self.raw(data)
                self.assertEqual(rc, 2, error)

    def test_c_and_adapter_deadline_and_queue_limits(self):
        self.assertEqual(self.raw(wire(seconds=0))[0], 3)
        self.assertEqual(self.raw(wire(queue=1_000_001))[0], 3)
        r = request(queue=1)
        with self.assertRaises(BudgetExceeded):
            self.backend.solve(r)
        with self.assertRaises(BudgetExceeded):
            self.backend.solve(replace(r, deadline=time.monotonic() - 1))
        # Deterministic timeout at the OS boundary: core.run_cmd must translate
        # the supervised timeout on the native binary (not upload transfer), and
        # the adapter must not return partial data.
        from kai import job_process
        real_run_supervised = job_process.run_supervised

        def timeout_kernel(cmd, **kw):
            if str(cmd[0]) == str(self.backend.binary):
                return job_process.SupervisedResult(
                    returncode=124, stdout=b"", stderr=b"", elapsed=1.0, timed_out=True)
            return real_run_supervised(cmd, **kw)

        with patch.object(job_process, "run_supervised", side_effect=timeout_kernel):
            with self.assertRaises(BudgetExceeded):
                self.backend.solve(request())
        self.assertEqual(list(self.work.iterdir()), [])

    def test_matches_both_legacy_models_and_hand_distances(self):
        for steps, effective, expected in ((ORTH, 1.6, 5.), (ORTH + DIAG, 1.5, 4.)):
            with self.subTest(steps=len(steps)):
                r = request(steps=steps, transition=effective)
                result = self.backend.solve(r)
                oracle = PythonBackend().solve(r)
                np.testing.assert_array_equal(result.distance_mm, oracle.distance_mm)
                self.assertEqual(result.distance_mm[0, 2, 3], expected)
                self.assertEqual(result.distance_mm[1, 0, 0], effective)
                self.assertAlmostEqual(result.distance_mm[1, 2, 3], expected + effective)
                self.assertEqual(result.predecessor.ravel()[0], 0)
                self.assertEqual(result.distance_mm.dtype, np.float64)
                self.assertEqual(result.predecessor.dtype, np.int64)
                self.assertTrue(result.distance_mm.flags.c_contiguous)
                self.assertTrue(result.predecessor.flags.c_contiguous)
                self.assertFalse(r.mask.flags.writeable)

    def test_noncanonical_boolean_storage_matches_python_without_mutation(self):
        expected = np.array([[[0., 1., math.inf]], [[1.6, 2.6, math.inf]]])
        for noncanonical in ("mask", "links", "both"):
            with self.subTest(noncanonical=noncanonical):
                mask_true = 255 if noncanonical in ("mask", "both") else 1
                link_true = 255 if noncanonical in ("links", "both") else 1
                mask_bytes = bytes([mask_true, mask_true, 0] * 2)
                link_bytes = bytes([link_true, 0, 0])
                mask = np.frombuffer(mask_bytes, dtype=np.bool_).reshape(2, 1, 3)
                links = np.frombuffer(link_bytes, dtype=np.bool_).reshape(1, 3)
                r = replace(request((2, 1, 3)), mask=mask, links=links)
                oracle = PythonBackend().solve(r)
                np.testing.assert_array_equal(oracle.distance_mm, expected)
                result = self.backend.solve(r)
                np.testing.assert_array_equal(result.distance_mm, expected)
                np.testing.assert_array_equal(result.distance_mm, oracle.distance_mm)
                self.assertEqual(mask.tobytes(), mask_bytes)
                self.assertEqual(links.tobytes(), link_bytes)

    def test_cleanup_preserves_primary_error_and_maps_cleanup_only_failure(self):
        for queue, expected_error in ((1, BudgetExceeded), (1000, BackendError)):
            with self.subTest(queue=queue):
                cleanup_error = PermissionError("synthetic sharing violation")
                with patch.object(shutil, "rmtree", side_effect=cleanup_error):
                    with self.assertRaises(expected_error) as caught:
                        self.backend.solve(request(queue=queue))
                if queue == 1:
                    self.assertIn("pending queue", str(caught.exception))
                    self.assertTrue(any("synthetic sharing violation" in note
                                        for note in caught.exception.__notes__))
                else:
                    self.assertIs(caught.exception.__cause__, cleanup_error)

    def test_destination_only_diagonal_disconnected_and_empty_sources(self):
        m = np.array([[[True, False], [False, True]]])
        m.flags.writeable = False
        for steps, expected in ((ORTH, math.inf), (ORTH + DIAG, 1.5)):
            r = replace(request((1, 2, 2), steps=steps), mask=m)
            result = self.backend.solve(r)
            self.assertEqual(result.distance_mm[0, 1, 1], expected)
            self.assertEqual(result.predecessor[0, 0, 1], -1)
        r = replace(r, sources=np.array([], dtype=np.int64))
        result = self.backend.solve(r)
        self.assertTrue(np.isposinf(result.distance_mm).all())
        self.assertTrue((result.predecessor == -1).all())

    def test_zero_cost_links_and_multiple_sources_terminate_at_sources(self):
        r = request(transition=0., steps=tuple((dy, dx, 0.) for dy, dx, _ in ORTH))
        r = replace(r, sources=np.array([0, 23], dtype=np.int64))
        result = self.backend.solve(r)
        self.assertTrue((result.distance_mm == 0).all())
        parents = result.predecessor.ravel()
        for start in range(parents.size):
            current = start
            seen = set()
            while current not in (0, 23):
                self.assertNotIn(current, seen)
                seen.add(current)
                current = int(parents[current])
            self.assertEqual(parents[current], current)

    def test_noninteger_costs_match_python_without_extra_rounding(self):
        r = request((2, 12, 13), steps=tuple((dy, dx, c * .05) for dy, dx, c in ORTH + DIAG))
        r = replace(r, transition_cost=1.625)
        actual, expected = self.backend.solve(r), PythonBackend().solve(r)
        np.testing.assert_array_equal(actual.distance_mm, expected.distance_mm)

    def test_native_spec_integrates_with_p7(self):
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (3.5, 2.5))
        zone(g, [rect(0, 0, 5, 5)])
        for model, expected in (("legacy-retm-4", 5.), ("legacy-gndgeo-8", 4.)):
            with self.subTest(model=model):
                result = geodesic(g, spec(a, b, model), run=self.run, backend=self.spec, paths=True)
                self.assertTrue(result["ok"], result["errors"])
                self.assertEqual(result["parameters"]["backend"], self.spec)
                data = result["data"]
                self.assertEqual(data["backend"]["name"], "native-geodesic")
                self.assertEqual(data["backend"]["provenance"], self.metadata)
                self.assertEqual(data["queries"][0]["targets"][0]["distance_mm"], expected)

    def test_outer_timeout_leaves_nothing_in_run_tmp(self):
        # 9 M occupied cells: request.bin existed from ~1.0 s to ~2.3 s when
        # measured, so a 1.6 s budget ends the call while the kernel runs. The
        # adapter's files formerly lived outside P7's folder and survived the kill.
        g = geometry()
        a = pad(g, 1, (.5, .5))
        zone(g, [rect(0, 0, 3000, 3000)])
        query = spec(a, a, "legacy-gndgeo-8", window=[0, 0, 3000, 3000], layers=["F.Cu"])
        result = geodesic(g, query, run=self.run, backend=self.spec,
                          budgets=Budgets(timeout_s=1.6, max_cells=9_000_000, max_bytes=2**30))
        self.assertEqual(result["completeness"], "timed_out")
        self.assertEqual(list((self.run.path / "tmp").iterdir()), [])

    def test_garbage_and_semantically_invalid_outputs_are_errors(self):
        r = request((1, 1, 2))
        good_header = struct.pack("<8sIIQ", b"KAIGER1\0", 1, 0, 2)
        cases = [
            b"garbage",
            b"X" * 24 + struct.pack("<ddqq", 0., 1., 0, 0),
            good_header + struct.pack("<ddqq", 0., math.nan, 0, 0),
            good_header + struct.pack("<ddqq", 0., 1., 0, 8),
            good_header + struct.pack("<ddqq", 0., 2., 0, 0),
            good_header + struct.pack("<ddqq", 0., 0., 0, 1),
        ]
        for payload in cases:
            def corrupt(command, **kwargs):
                Path(command[2]).write_bytes(payload)
                return 0, "", "", 0.
            # The adapter rejects wire damage; P7's single validation, which
            # every backend result passes, rejects the semantic damage.
            with self.subTest(payload=payload), patch.object(core, "run_cmd", side_effect=corrupt):
                with self.assertRaises(BackendError):
                    _validated_result(self.backend.solve(r), r)
        def crash(command, **kwargs):
            return 4, "", "synthetic I/O failure", 0.
        with patch.object(core, "run_cmd", side_effect=crash):
            with self.assertRaises(BackendError):
                self.backend.solve(r)

    def test_build_record_pins_msvc_x64_binary(self):
        m, data = self.metadata, self.binary.read_bytes()
        self.assertEqual(machine_field(data)[1], 0x8664)
        self.assertEqual(m["target"], {"arch": "x64", "pe_machine": "0x8664"})
        self.assertEqual(m["binary"]["sha256"], hashlib.sha256(data).hexdigest())
        source = ROOT / "src" / "kai" / "pcb_native" / "geo.c"
        self.assertEqual(m["source"]["sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertEqual(m["compiler"]["kind"], "msvc")
        self.assertIn(m["compiler"]["version"], m["compiler"]["banner"])
        self.assertEqual(m["command"][1:1 + len(m["flags"])], m["flags"])
        self.assertEqual(m["command"][-1 - len(m["link_flags"]):], ["/link", *m["link_flags"]])

    def test_refuses_i386_gcc_and_unrecorded_binaries(self):
        i386 = bytearray(self.binary.read_bytes())
        struct.pack_into("<H", i386, machine_field(i386)[0], 0x14c)  # record hash still matches
        cases = {
            "i386 image": (self.copy_build(bytes(i386))[0], "not an x64"),
            "legacy gcc schema": (self.copy_build(schema="kai.pcb-native-build/1")[0], "incompatible"),
            "gcc compiler": (self.copy_build(compiler={**self.metadata["compiler"], "kind": "gcc"})[0],
                             "incompatible"),
            "i386 target": (self.copy_build(target={"arch": "x86", "pe_machine": "0x14c"})[0],
                            "incompatible"),
            "no record": (self.copy_build()[0].with_name("missing.json"), "missing"),
        }
        for label, (path, reason) in cases.items():
            with self.subTest(label=label), self.assertRaisesRegex(BackendError, reason):
                self.native(path)

    def test_provenance_detects_binary_tampering_before_execution(self):
        path, binary = self.copy_build()
        backend = self.native(path)
        with binary.open("ab") as stream:
            stream.write(b"tampered")
        with patch.object(core, "run_cmd") as launch:
            with self.assertRaisesRegex(BackendError, "hash"):
                backend.solve(request())
            launch.assert_not_called()
        # P7 constructs the backend from its spec in the worker: a non-ok result.
        g = geometry()
        a, b = pad(g, 1, (.5, .5)), pad(g, 2, (3.5, 2.5))
        zone(g, [rect(0, 0, 5, 5)])
        result = geodesic(g, spec(a, b, "legacy-retm-4"), run=self.run, backend=self.native_spec(path))
        self.assertFalse(result["ok"])
        self.assertIn("hash", result["errors"][0]["reason"])


# Like cl.exe starting vctip.exe: the tool leaves a helper that inherits its
# output handles and outlives it; the tool itself then lingers argv[2] seconds.
TOOL = ("import pathlib, subprocess, sys, time; "
        "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdout=sys.stdout, stderr=sys.stderr); "
        "pathlib.Path(sys.argv[1]).write_text(str(helper.pid)); "
        "print('tool output', flush=True); time.sleep(float(sys.argv[2]))")


def alive(pid):
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    k.OpenProcess.restype = ctypes.c_void_p
    k.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    k.WaitForSingleObject.restype = ctypes.c_uint32
    k.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return k.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
    finally:
        k.CloseHandle(handle)


@unittest.skipUnless(os.name == "nt", "MSVC tool containment uses Windows Job Objects")
class ContainmentTests(unittest.TestCase):
    def test_tool_helpers_cannot_hold_output_or_outlive_the_tool(self):
        local = ROOT / "tools" / "pcb-native"
        local.mkdir(parents=True, exist_ok=True)
        for linger, timeout in ((1, 30), (60, 5)):
            with self.subTest(linger=linger), \
                    tempfile.TemporaryDirectory(prefix="contain-", dir=local) as tmp:
                folder, started = Path(tmp), time.monotonic()
                command = [sys.executable, "-c", TOOL, str(folder / "helper.pid"), str(linger)]
                if linger > timeout:
                    with self.assertRaisesRegex(RuntimeError, "tool timed out"):
                        run_contained(command, name="tool", folder=folder, env=None, timeout=timeout)
                else:
                    code, out, err = run_contained(command, name="tool", folder=folder,
                                                   env=None, timeout=timeout)
                    self.assertEqual((code, out.strip(), err), (0, b"tool output", b""))
                # Captured pipes would have blocked until the 60 s helper exited.
                self.assertLess(time.monotonic() - started, 20)
                self.assertFalse(alive(int((folder / "helper.pid").read_text())))
                self.assertEqual([entry.name for entry in folder.iterdir()], ["helper.pid"])


class BuildTests(unittest.TestCase):
    def test_missing_msvc_fails_clearly_without_fallback(self):
        local = ROOT / "tools" / "pcb-native"
        local.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="nomsvc-", dir=local) as tmp:
            output = Path(tmp) / "build"
            with patch.dict(os.environ, {"ProgramFiles(x86)": str(Path(tmp) / "absent")}), \
                    patch.object(subprocess, "Popen") as launched, \
                    self.assertRaisesRegex(MsvcUnavailable, "MSVC x64 unavailable.*no other compiler"):
                build(output)
            launched.assert_not_called()
            if os.name == "nt":
                self.assertEqual(list(output.iterdir()), [])
            else:
                self.assertFalse(output.exists(), "unsupported hosts must not prepare a native build directory")


if __name__ == "__main__":
    unittest.main()
