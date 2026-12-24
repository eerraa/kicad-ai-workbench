"""Native geodesic backend; Python remains the default.

P7's worker constructs NativeBackend(provenance_file, record_sha256=...,
work=...) from the validated spec {"name": "native", "build_record",
"build_record_sha256"}; geodesic() never accepts a backend object. It never
builds or discovers an executable automatically. Only an MSVC x64 build record
from scripts/pcb_native/build.py (kai.pcb-native-build/2) whose bytes match
record_sha256 and whose binary hash and PE machine 0x8664 match is used; i386,
gcc-built or unrecorded binaries raise BackendError. Each solve keeps its
transfer files in a new subfolder of the caller-supplied work folder and removes
that subfolder afterwards; the work folder itself belongs to the caller, which
removes it (also after terminating this process). Cleanup failures never
replace an active execution error. This adapter checks only its wire format;
P7's _validated_result is the single semantic check of every result.
The JSON provenance property is a pinned build record, rechecked before use.

The mechanism every native kernel shares lives here too: native_spec (the
validated backend spec, the only way to select a kernel), BuildRecord (a pinned
record of one operation in build.OPERATIONS, rechecked before every use),
transfer (supervised disk I/O bounded by the caller's deadline) and
remove_folder (cleanup that never replaces an active error).
pcb_route_native.py runs the routing kernel through them.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time

import numpy as np
from kai.pcb_native.build import FLAGS, LINK_FLAGS, OPERATIONS, SCHEMA, TARGET, command, pe_header

from .. import core
from ..pcb_contract import ContractError
from ..pcb_geodesic import BackendError, BudgetExceeded, KernelResult


INPUT = struct.Struct("<8sIIqqqQQQQQQdd")
OUTPUT = struct.Struct("<8sIIQ")
STEP = struct.Struct("<iid")
MAX_CELLS = OPERATIONS["geodesic"]["limits"]["max_cells"]
MAX_QUEUE = OPERATIONS["geodesic"]["limits"]["max_queue"]
MAX_BYTES = OPERATIONS["geodesic"]["limits"]["max_bytes"]
BUILD = Path(__file__).resolve().with_name("build.py")
SPEC = ("name", "build_record", "build_record_sha256")


class DeadlineExceeded(BudgetExceeded):
    """The caller's total deadline passed; geodesic treats it as any budget."""


def remaining(deadline):
    """Seconds left before the absolute time.monotonic() deadline, else raise."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise DeadlineExceeded("native total deadline exceeded")
    return left


def _remaining(request):
    return remaining(request.deadline)


def _hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _plain_file(path):
    path = Path(path).absolute()
    if core.path_hazard(str(path)):
        raise BackendError("unsafe native build path")
    for parent in (path, *path.parents):
        if core.is_link(parent):
            raise BackendError("native build path contains link/junction")
    if core.entry_problem(path) or not path.is_file():
        raise BackendError("native build file is missing, linked or not a file")
    return path


def _request(request):
    m, links, sources = request.mask, request.links, request.sources
    for a, dtype, ndim in ((m, np.bool_, 3), (links, np.bool_, 2), (sources, np.int64, 1)):
        if not isinstance(a, np.ndarray) or a.dtype != dtype or a.ndim != ndim or not a.flags.c_contiguous:
            raise BackendError("invalid request array dtype/dimensions/layout")
    if m.shape[0] not in (1, 2) or min(m.shape) <= 0 or links.shape != m.shape[1:]:
        raise BackendError("invalid request dimensions")
    if m.size > MAX_CELLS:
        raise BudgetExceeded(f"native raster has {m.size} cells; max_cells={MAX_CELLS}")
    if (isinstance(request.max_queue, bool) or not isinstance(request.max_queue, int)
            or request.max_queue <= 0):
        raise BackendError("invalid max_queue")
    if request.max_queue > MAX_QUEUE or len(sources) > request.max_queue:
        raise BudgetExceeded("native queue budget exceeded")
    if m.size * 17 + links.size + request.max_queue * 16 > MAX_BYTES:
        raise BudgetExceeded("native kernel memory budget exceeded")
    if (not math.isfinite(request.deadline) or not math.isfinite(request.transition_cost)
            or request.transition_cost < 0):
        raise BackendError("invalid deadline/transition cost")
    _remaining(request)
    if (len(sources) and (sources[0] < 0 or sources[-1] >= m.size
                         or (sources[1:] <= sources[:-1]).any()
                         or not m.ravel()[sources].all())):
        raise BackendError("sources must be sorted unique occupied indices")
    if not isinstance(request.steps, tuple) or len(request.steps) > 8:
        raise BackendError("expected at most eight explicit neighbour steps")
    seen = set()
    for step in request.steps:
        if not isinstance(step, tuple) or len(step) != 3:
            raise BackendError("invalid step record")
        dy, dx, cost = step
        if (type(dy) is not int or type(dx) is not int or dy not in (-1, 0, 1)
                or dx not in (-1, 0, 1) or (dy, dx) == (0, 0)
                or (dy, dx) in seen or not math.isfinite(cost) or cost < 0):
            raise BackendError("invalid or duplicate movement")
        seen.add((dy, dx))


def _write_request(path, request):
    layers, height, width = request.mask.shape
    with io.BytesIO() as stream:
        stream.write(INPUT.pack(b"KAIGEO1\0", 1, INPUT.size, layers, height, width,
                                request.mask.size, request.mask.size, request.links.size,
                                len(request.sources), len(request.steps), request.max_queue,
                                _remaining(request), request.transition_cost))
        for step in request.steps:
            stream.write(STEP.pack(*step))
        for a in (request.mask, request.links, request.sources):
            flat = a.ravel()
            for start in range(0, flat.size, 65536):
                _remaining(request)
                chunk = flat[start:start + 65536]
                if a.dtype == np.bool_:
                    # NumPy bool storage can be noncanonical; the wire requires 0/1.
                    chunk = chunk.astype(np.uint8)
                stream.write(chunk.tobytes())
        _remaining(request)
        payload = stream.getvalue()
    transfer(path, request.deadline, payload=payload)


def transfer(path, deadline, *, payload=None, size=None):
    """Supervise disk I/O as well as pipe transfer: a stuck disk cannot pin solve.

    Writes payload to the new file path, or returns at most size + 1 bytes
    read from it, before the absolute deadline (DeadlineExceeded).
    Runs through job_process.run_supervised with Windows Job Object containment
    and core.tool_env isolation.
    """
    from .. import job_process, operation_context
    if payload is not None:
        code = ("import sys; data=sys.stdin.buffer.read(int(sys.argv[2])+1); "
                "assert len(data)==int(sys.argv[2]); "
                "f=open(sys.argv[1],'xb'); f.write(data); f.close()")
        count = len(payload)
    else:
        code = ("import sys; "
                "f=open(sys.argv[1],'rb'); data=f.read(int(sys.argv[2])+1); "
                "f.close(); sys.stdout.buffer.write(data)")
        count = size
    op = operation_context.current()
    result = job_process.run_supervised(
        [sys.executable, "-c", code, str(path), str(count)],
        cwd=path.parent,
        env=core.tool_env({"TMP": str(path.parent), "TEMP": str(path.parent),
                           "TMPDIR": str(path.parent)}),
        timeout=remaining(deadline),
        cancel_check=op.cancel_check if op is not None else None,
        stdin_bytes=payload,
        temp_dir=path.parent,
    )
    if result.timed_out:
        raise DeadlineExceeded("native file/pipe transfer deadline exceeded")
    if result.cancelled:
        raise BackendError("native file transfer cancelled")
    remaining(deadline)
    if result.returncode:
        raise BackendError("native file transfer failed: " +
                           result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def _read_result(path, request):
    """Wire integrity only; P7 validates every backend result's semantics once."""
    cells = request.mask.size
    raw = transfer(path, request.deadline, size=OUTPUT.size + cells * 16)
    if len(raw) != OUTPUT.size + cells * 16:
        raise BackendError("native output size mismatch")
    if OUTPUT.unpack_from(raw) != (b"KAIGER1\0", 1, 0, cells):
        raise BackendError("native output header mismatch")
    d = np.frombuffer(raw, dtype="<f8", count=cells, offset=OUTPUT.size).reshape(request.mask.shape)
    p = np.frombuffer(raw, dtype="<i8", count=cells,
                      offset=OUTPUT.size + cells * 8).reshape(request.mask.shape)
    _remaining(request)
    return KernelResult(d, p)


def native_spec(value, path="/backend"):
    """Validated copy of {"name": "native", "build_record", "build_record_sha256"}.

    The only way to select a native kernel: an absolute build record path and
    the SHA-256 of its exact bytes. Any value but a plain dict is refused
    before attribute access (ContractError).
    """
    if type(value) is not dict:
        raise ContractError(path, "expected a backend spec object; backend instances are refused")
    missing, extra = set(SPEC) - value.keys(), value.keys() - set(SPEC)
    if missing or extra:
        raise ContractError(path, f"missing fields {sorted(missing)}; unknown fields {sorted(extra)}")
    if value["name"] != "native":
        raise ContractError(path + "/name", "expected native")
    record, digest = value["build_record"], value["build_record_sha256"]
    if type(record) is not str or not Path(record).is_absolute():
        raise ContractError(path + "/build_record", "expected an absolute build record path")
    if type(digest) is not str or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ContractError(path + "/build_record_sha256", "expected lowercase hex SHA-256")
    return {key: value[key] for key in SPEC}


class BuildRecord:
    """A pinned build record of one build.OPERATIONS entry (BackendError if unfit).

    Accepted only if its bytes match record_sha256 and it records an MSVC x64
    build of that operation's protocol, limits, reviewed source and build
    script, with the shared flags, whose PE32+ x64 binary sits beside it with
    the recorded hash. verify() repeats every check and returns the binary.
    """

    def __init__(self, provenance_file, *, record_sha256, operation):
        self.path = Path(provenance_file).absolute()
        self.operation = OPERATIONS[operation]
        try:
            path = _plain_file(self.path)
            if path.stat().st_size > 65536:
                raise BackendError("native provenance exceeds size limit")
            self.raw = path.read_bytes()
            if hashlib.sha256(self.raw).hexdigest() != record_sha256:
                raise BackendError("native build record does not match build_record_sha256")
            self.record = json.loads(self.raw)
            self.verify()
        except BackendError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise BackendError(f"invalid native provenance: {exc}") from exc

    def verify(self):
        r, operation = self.record, self.operation
        if (_plain_file(self.path).read_bytes() != self.raw
                or r["schema"] != SCHEMA or r["protocol"] != operation["protocol"]
                or r["compiler"]["kind"] != "msvc"
                or not r["compiler"]["path"] or not r["compiler"]["version"]
                or r["flags"] != list(FLAGS) or r["link_flags"] != list(LINK_FLAGS)
                or r["target"] != TARGET
                or r["limits"] != operation["limits"]):
            raise BackendError("native build provenance is incompatible or changed; "
                               "rebuild with `python -m kai.pcb_native.build` (MSVC x64)")
        for field in ("source", "build_script", "compiler", "linker", "binary"):
            if not re.fullmatch(r"[0-9a-f]{64}", r[field]["sha256"]):
                raise BackendError("invalid native build hash")
        if r["command"] != command(r["compiler"]["path"], r["source"]["path"], r["binary"]["path"]):
            raise BackendError("native build command/provenance mismatch")
        for field, expected in (("source", operation["source"]), ("build_script", BUILD)):
            if _hash(_plain_file(expected)) != r[field]["sha256"]:
                raise BackendError(f"native {field} hash mismatch; rebuild reviewed source")
        binary = _plain_file(r["binary"]["path"])
        if binary.parent != self.path.parent or _hash(binary) != r["binary"]["sha256"]:
            raise BackendError("native binary hash/path mismatch")
        machine, magic = pe_header(binary)
        if (machine, magic) != (int(TARGET["pe_machine"], 16), 0x20B):
            raise BackendError(f"native binary is not an x64 PE32+ image (machine {machine:#06x}); "
                               "i386 builds are refused")
        self.binary = binary
        return binary


def remove_folder(folder, primary):
    """Remove a call's transfer folder; a failure becomes a note on the active
    primary error, or a BackendError when there is none."""
    try:
        shutil.rmtree(folder)
    except Exception as exc:
        message = f"native temporary cleanup failed for {folder}: {exc}"
        if primary is not None:
            primary.add_note(message)
        else:
            raise BackendError(message) from exc


class NativeBackend:
    name = "native-geodesic"

    def __init__(self, provenance_file, *, record_sha256, work):
        self.work = Path(work).absolute()
        self._build = BuildRecord(provenance_file, record_sha256=record_sha256, operation="geodesic")
        self.record_path, self.binary = self._build.path, self._build.binary

    @property
    def provenance(self):
        return json.loads(self._build.raw)

    def _verify(self):
        self.binary = self._build.verify()

    def solve(self, request):
        folder = None
        primary = None
        try:
            _request(request)
            self._verify()
            _remaining(request)
            # Only inside the caller's folder: the caller removes it even when
            # this process is terminated before the cleanup below can run.
            folder = Path(tempfile.mkdtemp(prefix="pcb-native-", dir=self.work))
            input_path, output_path = folder / "request.bin", folder / "result.bin"
            _write_request(input_path, request)
            # The C executable never launches children; run_cmd kills and waits
            # for this subprocess on timeout. Its own budget also bounds it if
            # P7's outer supervisor terminates the worker first.
            rc, _, err, _ = core.run_cmd(
                [self.binary, input_path, output_path], cwd=folder,
                timeout=_remaining(request),
                env={"TMP": str(folder), "TEMP": str(folder), "TMPDIR": str(folder)})
            if rc in (3, 124):
                raise BudgetExceeded(f"native budget exceeded: {err.strip()}")
            if rc:
                raise BackendError(f"native execution failed ({rc}): {err.strip()}")
            _remaining(request)
            return _read_result(output_path, request)
        except (BackendError, BudgetExceeded) as exc:
            primary = exc
            raise
        except MemoryError as exc:
            primary = BudgetExceeded("native adapter allocation budget exhausted")
            raise primary from exc
        except Exception as exc:
            primary = BackendError(f"native execution/protocol failure: {exc}")
            raise primary from exc
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if folder is not None:
                remove_folder(folder, primary)
