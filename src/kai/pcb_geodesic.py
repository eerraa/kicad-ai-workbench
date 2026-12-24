"""Diagnostic ground geodesics, not electrical return-current simulation.

Public API: geodesic(geometry, queries, *, run, paths=False, backend=None,
budgets=Budgets()). Geometry accepts canonical dictionaries, complete P2
envelopes, Snapshot objects or JSON paths; queries accept dictionaries or JSON
paths; run is the project Run whose tmp/ holds the call's work folder. The
return is a P1 result envelope, never an acceptance decision.

Query schema (all top-level fields required, no implicit model or fill choice):
  {"model": "legacy-retm-4" | "legacy-gndgeo-8", "resolution": 0.05,
   "window": [x0,y0,x1,y1], "net": "GND", "layers": ["F.Cu","B.Cu"],
   "fills": "saved" | "refilled", "transition_cost": 1.6,
   "queries": [{"sources": [selector,...], "targets": [selector,...]},...]}
A selector is {"ref":"U1","pad":"45"} or {"uuid":"full-pad-uuid"}, with
optional "layers". Duplicate ref/number matches are errors: select UUIDs instead.
Sources are a union; each target gets its own distance and optional target-to-
source path. Empty cell sets and disconnected targets have distance_mm=null.

Both models use strict interior cell centres on a window-anchored raster.
retm: four neighbours, exact requested transition cost, nearest shared copper
cell inside the via diameter / pad minor-drill disk (row-major tie break).
gndgeo: eight neighbours, diagonals 1.5 cells, DESTINATION ONLY (corner cutting
is intentional legacy behaviour); transition at floor((position-origin)/res),
cost round(2*requested/res)*res/2 (Python ties-to-even, as in gndgeo/gg).
Only physical plated pads and vias spanning both selected layers link layers.

The historical masks included plated drill apertures. Canonical polygons have
those subtracted. These explicitly legacy models project a plated drill back
onto each nonempty pad/via copper polygon, preserving all other polygon holes.
This is a stated model approximation, NOT a modification of canonical geometry.
Slots use their actual oriented capsule; retm's transition search still uses
the minor drill circle. NPTH holes are never projected or linked. Actual via
spans and canonical arcs are respected, unlike the old dump's lossy geometry.

The backend is chosen only by a validated spec, never by an object:
backend=None means {"name": "python"}; native is {"name": "native",
"build_record": <absolute path of N's kai.pcb-native-build/2 provenance.json>,
"build_record_sha256": <SHA-256 of that file's bytes>}. Missing or unknown
fields and every object instance, built-in or not, are refused with a non-ok
result before anything is serialized. The validated spec is recorded as
parameters.backend and the worker constructs the backend from it, so the
backend that runs cannot diverge from the record. Packet N's kernel interface
Backend.solve(KernelRequest) -> KernelResult is unchanged; P7's
_validated_result is the single validation of every backend result.

Each call allocates one unique work folder under run/tmp (pcb_io.allocate_temp).
It holds serialized dict geometry and, for native, NativeBackend's per-solve
request/response files, and is the worker's TEMP/TMP/TMPDIR. The parent
removes it after the worker tree has exited or been terminated, on every exit
path.

What the wall-clock bound (budgets.timeout_s) covers: the clock starts at entry,
before any parent work. Everything in the supervised worker is preemptively
bounded: file loading, validation, rasterization, kernel-request serialization,
solving (including native subprocesses), output validation and result
serialization/transfer. Pipe I/O uses the remaining time; an overrun
terminates the worker and all its descendants (Windows Job Object / POSIX
process group). Parent work is bounded but not preemptible CPython work: spec
validation, work-folder allocation, one JSON serialization of dict geometry
capped by max_input_bytes (64 MiB by default; paths are passed unchanged), the
capped control payload, process creation and decoding the capped result. Its
time is charged and checked afterwards; an overrun anywhere is a non-ok
timed_out result, never a success. After an overrun, termination
acknowledgement (up to 1 s), the worker wait (up to 1 s) and work-folder
removal (up to 1 s of retries while exited processes release file handles) may
add time beyond the budget.
CLI/run result-artifact allocation remains P10's responsibility via pcb_io.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Protocol

import numpy as np
import shapely
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from .pcb_contract import ContractError, result_envelope, validate_geometry, validate_result
from .pcb_snapshot import Snapshot


MODELS = ("legacy-retm-4", "legacy-gndgeo-8")
VERSION = "kai.pcb-geodesic/1"


@dataclass(frozen=True)
class Budgets:
    """Hard cells/queue limits; estimated raster/kernel RAM, not a GEOS RSS cap."""

    max_cells: int = 5_000_000  # sum across selected layers
    max_bytes: int = 512 * 1024 * 1024
    max_queue: int = 1_000_000
    max_input_bytes: int = 64 * 1024 * 1024
    timeout_s: float = 120.0


class BudgetExceeded(RuntimeError):
    """Backend must raise this on any allocation, queue or deadline limit."""


class BackendError(RuntimeError):
    """Backend/protocol failure; never convert to unreachable."""


@dataclass(frozen=True)
class KernelRequest:
    """N ABI v1 (no board parsing, file selection, or implicit cost policy).

    mask: C-contiguous bool[L,H,W], L=1 or 2.
    links: C-contiguous bool[H,W]; true joins the two occupied layer cells.
    sources: sorted unique int64 flat C-order indices, all occupied.
    steps: (dy,dx,cost_mm) tuples; diagonal legality is destination-only.
    transition_cost: nonnegative finite mm, already model-quantized.
    deadline: absolute time.monotonic() deadline in this worker.
    max_queue: maximum simultaneously pending heap entries.
    All arrays are read-only to the backend. Full graph solve is required.
    Raise BudgetExceeded for limits, BackendError for execution/protocol errors.
    Do not return partial arrays as a KernelResult. A native adapter must bound
    subprocess time by deadline-now and include source/compiler/flags/binary
    hashes in its JSON provenance property. Never run historical executables.
    """

    mask: np.ndarray
    links: np.ndarray
    sources: np.ndarray
    steps: tuple
    transition_cost: float
    deadline: float
    max_queue: int


@dataclass(frozen=True)
class KernelResult:
    """C-contiguous float64 distance_mm[L,H,W], int64 predecessor[L,H,W].

    Unreachable distance is +inf and predecessor -1. Sources have distance 0
    and predecessor equal to their own flat index. Every other reachable cell
    has an occupied adjacent/link predecessor giving its distance plus the
    edge cost. Predecessor chains must terminate at an actual source, including
    when layer transitions cost zero. No NaNs, negative costs or sentinel
    finite distances. Equal-cost path choice is unspecified.
    """

    distance_mm: np.ndarray
    predecessor: np.ndarray


class Backend(Protocol):
    """Kernel adapter; name is nonempty text and provenance a JSON object.

    solve must finish the full graph, not only the requested targets. P7 checks
    every predecessor, source reachability and Bellman inequality independently
    (_validated_result, the single result validation); adapters check only
    their own transport.
    The supervisor contains the worker AND subprocess descendants (Windows Job
    Object / POSIX process group). Adapters must not escape that containment.
    """

    name: str
    provenance: dict

    def solve(self, request: KernelRequest) -> KernelResult: ...


def _deadline(deadline):
    if time.monotonic() >= deadline:
        raise BudgetExceeded("total deadline exceeded")


class PythonBackend:
    """Default NumPy storage + heapq Dijkstra, no native executable."""

    name = "python-numpy"
    provenance = {"implementation": VERSION, "numpy": np.__version__}

    def solve(self, request):
        m = request.mask
        layers, height, width = m.shape
        plane = height * width
        flat = m.ravel()
        dist = np.full(m.size, np.inf, dtype=np.float64)
        parent = np.full(m.size, -1, dtype=np.int64)
        if len(request.sources) > request.max_queue:
            raise BudgetExceeded("source queue exceeds max_queue")
        pending = []
        for source in request.sources:
            c = int(source)
            dist[c], parent[c] = 0, c
            pending.append((0.0, c))
        heapq.heapify(pending)
        iterations = 0
        while pending:
            iterations += 1
            if iterations % 1024 == 0:
                _deadline(request.deadline)
            d, c = heapq.heappop(pending)
            if d != dist[c]:
                continue
            layer, rem = divmod(c, plane)
            y, x = divmod(rem, width)
            neighbours = []
            for dy, dx, cost in request.steps:
                a, b = y + dy, x + dx
                if 0 <= a < height and 0 <= b < width:
                    neighbours.append((layer * plane + a * width + b, cost))
            if layers == 2 and request.links[y, x]:
                neighbours.append(((1 - layer) * plane + rem, request.transition_cost))
            for n, cost in neighbours:
                nd = d + cost
                if flat[n] and nd < dist[n]:
                    if len(pending) >= request.max_queue:
                        raise BudgetExceeded("pending heap exceeds max_queue")
                    dist[n], parent[n] = nd, c
                    heapq.heappush(pending, (nd, n))
        _deadline(request.deadline)
        return KernelResult(dist.reshape(m.shape), parent.reshape(m.shape))


def _object(value, required, optional=(), path="/queries"):
    if not isinstance(value, dict):
        raise ContractError(path, "expected object")
    missing, extra = set(required) - value.keys(), value.keys() - set(required) - set(optional)
    if missing or extra:
        raise ContractError(path, f"missing fields {sorted(missing)}; unknown fields {sorted(extra)}")


def _positive(value, path, *, zero=False):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or (value < 0 if zero else value <= 0)):
        raise ContractError(path, "expected finite nonnegative number" if zero else "expected finite positive number")


def _validate_spec(spec, geometry):
    _object(spec, ("model", "resolution", "window", "net", "layers", "fills",
                   "transition_cost", "queries"))
    if spec["model"] not in MODELS:
        raise ContractError("/model", "expected an explicitly named legacy model")
    _positive(spec["resolution"], "/resolution")
    _positive(spec["transition_cost"], "/transition_cost", zero=True)
    win = spec["window"]
    if (not isinstance(win, list) or len(win) != 4
            or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in win)
            or win[0] >= win[2] or win[1] >= win[3]):
        raise ContractError("/window", "expected finite ordered [x0,y0,x1,y1]")
    layers = spec["layers"]
    if (not isinstance(layers, list) or not layers or len(layers) > 2
            or any(l not in ("F.Cu", "B.Cu") or l not in geometry["layers"] for l in layers)
            or len(set(layers)) != len(layers)):
        raise ContractError("/layers", "legacy models require one or both enabled outer copper layers")
    if not isinstance(spec["net"], str) or spec["net"] not in geometry["nets"]:
        raise ContractError("/net", "unknown net")
    if spec["fills"] not in ("saved", "refilled"):
        raise ContractError("/fills", "select saved or refilled explicitly")
    mode = geometry["provenance"]["fill_mode"]
    if mode != "both" and spec["fills"] != {"saved": "saved", "refill": "refilled"}[mode]:
        raise ContractError("/fills", "requested fill was not extracted")
    if not isinstance(spec["queries"], list) or not spec["queries"]:
        raise ContractError("/queries", "expected nonempty list")
    for q in spec["queries"]:
        _object(q, ("sources", "targets"))
        for field in ("sources", "targets"):
            if not isinstance(q[field], list) or not q[field]:
                raise ContractError("/queries/" + field, "expected nonempty selector list")


def _polygons(rings):
    parts = [Polygon(r["outer"], r["holes"]) for r in rings]
    if any(not p.is_valid for p in parts):
        raise ContractError("/geometry", "invalid polygon topology; no silent geometry repair")
    return unary_union(parts)


def _drill(pad):
    drill = pad["drill"]
    x, y = drill["pos"]
    w, h = drill["size"]
    if w == h:
        return Point(x, y).buffer(w / 2)
    delta = abs(w - h) / 2
    points = [(-delta, 0), (delta, 0)] if w > h else [(0, -delta), (0, delta)]
    shape = LineString(points).buffer(min(w, h) / 2)
    # KiCad positive rotation is counterclockwise in a y-down board frame.
    return affinity.translate(affinity.rotate(shape, -drill["rotation"], origin=(0, 0)), x, y)


def _arc(track, tolerance):
    a, b, c = track["start"], track["mid"], track["end"]
    bx, by, cx, cy = b[0] - a[0], b[1] - a[1], c[0] - a[0], c[1] - a[1]
    cross = bx * cy - by * cx
    ux = ((bx * bx + by * by) * cy - (cx * cx + cy * cy) * by) / (2 * cross)
    uy = (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / (2 * cross)
    radius = math.hypot(ux, uy)
    start = math.atan2(-uy, -ux)
    mid = (math.atan2(by - uy, bx - ux) - start) % math.tau
    end = (math.atan2(cy - uy, cx - ux) - start) % math.tau
    sweep = end if mid < end else end - math.tau
    step = 2 * math.acos(max(-1, 1 - min(tolerance, radius) / radius))
    if step == 0 or abs(sweep) / step > 1_000_000:
        raise BudgetExceeded("arc tessellation exceeds one million segments")
    n = max(2, math.ceil(abs(sweep) / step))
    angles = start + np.arange(n + 1) * (sweep / n)
    return LineString(np.column_stack((a[0] + ux + radius * np.cos(angles),
                                      a[1] + uy + radius * np.sin(angles)))).buffer(track["width"] / 2)


def _copper(item, selected, fill_mode):
    states = item.get("copper_by_fill")
    if states is None:
        if fill_mode != {"saved": "saved", "refilled": "refill"}[selected]:
            raise ContractError("/copper_by_fill/" + selected,
                                "copper without per-fill states requires matching single-state provenance")
        return item["copper"]
    if states[selected] is None:
        raise ContractError("/copper_by_fill/" + selected, "requested copper state was not extracted")
    return states[selected]


class _Raster:
    def __init__(self, geometry, spec, budgets, deadline):
        self.spec, self.deadline = spec, deadline
        self.layers, self.res = spec["layers"], spec["resolution"]
        x0, y0, x1, y1 = spec["window"]
        ratios = ((x1 - x0) / self.res, (y1 - y0) / self.res)
        if any(not math.isfinite(r) or r > budgets.max_cells for r in ratios):
            raise BudgetExceeded("raster dimensions exceed max_cells before allocation")
        width, height = (math.ceil(r) for r in ratios)
        count = width * height * len(self.layers)
        if count > budgets.max_cells:
            raise BudgetExceeded(f"raster has {count} cells; max_cells={budgets.max_cells}")
        # Includes masks, distances, predecessors, output validation and raster
        # chunks, plus a conservative Python heap-entry allowance.
        estimate = count * 48 + budgets.max_queue * 112
        if estimate > budgets.max_bytes:
            raise BudgetExceeded(f"estimated raster/kernel bytes {estimate} exceed max_bytes")
        _deadline(deadline)
        self.shape = (len(self.layers), height, width)
        self.mask = np.zeros(self.shape, dtype=np.bool_)
        self.links = np.zeros((height, width), dtype=np.bool_)
        self.xs = x0 + (np.arange(width) + 0.5) * self.res
        self.ys = y0 + (np.arange(height) + 0.5) * self.res
        self.window = box(x0, y0, x1, y1)
        self.pads, self.transitions = {}, []
        shapes = {layer: [] for layer in self.layers}
        self.footprints = {f["id"].lower(): f["ref"] for f in geometry["footprints"]}
        self.pad_records = geometry["pads"]
        for pad in geometry["pads"]:
            _deadline(deadline)
            pg = {}
            for layer in self.layers:
                copper = _polygons(_copper(pad, spec["fills"], geometry["provenance"]["fill_mode"]).get(layer, []))
                if pad["plated"] and not copper.is_empty:
                    copper = copper.union(_drill(pad))
                pg[layer] = copper
                if pad["net"] == spec["net"]:
                    shapes[layer].append(copper)
            self.pads[pad["id"].lower()] = pg
            if pad["net"] == spec["net"] and pad["plated"]:
                self.transitions.append((pad["drill"]["pos"], min(pad["drill"]["size"]),
                                         pad["layers"]))
        for via in geometry["vias"]:
            if via["net"] != spec["net"]:
                continue
            _deadline(deadline)
            for layer in self.layers:
                copper = _polygons(_copper(via, spec["fills"], geometry["provenance"]["fill_mode"]).get(layer, []))
                if not copper.is_empty:
                    shapes[layer].append(copper.union(Point(via["pos"]).buffer(via["drill"] / 2)))
            self.transitions.append((via["pos"], via["diameter"], via["layers"]))
        for track in geometry["tracks"]:
            if track["net"] == spec["net"] and track["layer"] in shapes:
                _deadline(deadline)
                shape = (_arc(track, geometry["provenance"]["tolerance"]) if track["kind"] == "arc"
                         else LineString([track["start"], track["end"]]).buffer(track["width"] / 2))
                shapes[track["layer"]].append(shape)
        for graphic in geometry.get("copper_graphics", []):
            if graphic["net"] == spec["net"] and graphic["layer"] in shapes:
                _deadline(deadline)
                shapes[graphic["layer"]].append(_polygons(graphic["polygons"]))
        for zone in geometry["zones"]:
            if zone["net"] == spec["net"] and not zone["rule_area"]:
                _deadline(deadline)
                fill = zone["fills"][spec["fills"]]
                if fill is None:
                    raise ContractError("/fills", "requested zone fill is absent")
                for layer in self.layers:
                    shapes[layer].append(_polygons(fill.get(layer, [])))
        for l, layer in enumerate(self.layers):
            _deadline(deadline)
            shape = unary_union(shapes[layer]).intersection(self.window)
            self.mask[l] = self.cells(shape)
        self._links()
        self.estimated_bytes = estimate

    def cells(self, shape):
        _deadline(self.deadline)
        result = np.zeros(self.shape[1:], dtype=np.bool_)
        if shape.is_empty:
            return result
        x0, y0, x1, y1 = shape.bounds
        lo, hi = np.searchsorted(self.xs, [x0, x1], side="left")
        bottom, top = np.searchsorted(self.ys, [y0, y1], side="left")
        if hi == lo:
            return result
        rows = max(1, 65536 // (hi - lo))
        for y in range(bottom, top, rows):
            _deadline(self.deadline)
            stop = min(y + rows, top)
            result[y:stop, lo:hi] = shapely.contains_xy(
                shape, self.xs[None, lo:hi], self.ys[y:stop, None])
        return result

    def _links(self):
        if len(self.layers) != 2:
            return
        x0, y0, x1, y1 = self.spec["window"]
        for pos, diameter, span in self.transitions:
            _deadline(self.deadline)
            if not set(self.layers) <= set(span):
                continue
            x, y = pos
            if self.spec["model"] == MODELS[1]:
                if not (x0 <= x < x1 and y0 <= y < y1):
                    continue
                j, i = int((x - x0) / self.res), int((y - y0) / self.res)
                if self.mask[0, i, j] and self.mask[1, i, j]:
                    self.links[i, j] = True
            else:
                eligible = self.cells(Point(pos).buffer(diameter / 2)) & self.mask[0] & self.mask[1]
                ii, jj = np.nonzero(eligible)
                if len(ii):
                    k = np.argmin((self.xs[jj] - x) ** 2 + (self.ys[ii] - y) ** 2)
                    self.links[ii[k], jj[k]] = True

    def endpoint(self, selector):
        if not isinstance(selector, dict):
            raise ContractError("/endpoint", "expected selector object")
        if "uuid" in selector:
            _object(selector, ("uuid",), ("layers",), "/endpoint")
            uid = selector["uuid"]
            matches = [p for p in self.pad_records if isinstance(uid, str) and p["id"].lower() == uid.lower()]
        else:
            _object(selector, ("ref", "pad"), ("layers",), "/endpoint")
            matches = [p for p in self.pad_records if self.footprints[p["footprint"].lower()] == selector["ref"]
                       and p["number"] == selector["pad"]]
        if len(matches) != 1:
            raise ContractError("/endpoint", "selector must resolve exactly one pad; use UUID for duplicates")
        pad = matches[0]
        if pad["net"] != self.spec["net"]:
            raise ContractError("/endpoint", "pad is not on the requested reference net")
        layers = selector.get("layers", self.layers)
        if (not isinstance(layers, list) or not layers or len(set(layers)) != len(layers)
                or any(l not in self.layers for l in layers)):
            raise ContractError("/endpoint/layers", "expected nonempty subset of query layers")
        cells = []
        intersects = False
        has_copper = False
        plane = self.shape[1] * self.shape[2]
        for l, layer in enumerate(self.layers):
            if layer not in layers:
                continue
            shape = self.pads[pad["id"].lower()][layer]
            has_copper |= not shape.is_empty
            intersects |= not shape.is_empty and shape.intersects(self.window)
            ids = np.flatnonzero(self.cells(shape) & self.mask[l])
            cells.extend((ids + l * plane).tolist())
        x0, y0, x1, y1 = self.spec["window"]
        if not has_copper:
            x, y = pad["pos"]
            intersects = x0 <= x < x1 and y0 <= y < y1
        return np.array(cells, dtype=np.int64), {
            "selector": selector, "pad_uuid": pad["id"], "cell_count": len(cells),
            "status": "ready" if cells else ("empty" if intersects else "out_of_window"),
        }


def _validated_result(result, request):
    if not isinstance(result, KernelResult):
        raise BackendError("backend did not return KernelResult")
    d, p = result.distance_mm, result.predecessor
    for a, dtype in ((d, np.float64), (p, np.int64)):
        if not isinstance(a, np.ndarray) or a.shape != request.mask.shape or a.dtype != dtype or not a.flags.c_contiguous:
            raise BackendError("backend array shape/dtype/layout mismatch")
    d, p = d.ravel(), p.ravel()
    occupied = request.mask.ravel()
    # Chunk checks so backend-output validation also respects the same deadline.
    for start in range(0, d.size, 65536):
        _deadline(request.deadline)
        sl = slice(start, start + 65536)
        reachable = np.isfinite(d[sl])
        if (np.isnan(d[sl]).any() or (d[sl] < 0).any()
                or (reachable & ~occupied[sl]).any()
                or ((p[sl] != -1) & ~reachable).any()
                or ((p[sl] < 0) & reachable).any() or (p[sl] >= d.size).any()):
            raise BackendError("backend returned invalid distances/predecessors")
    if (d[request.sources] != 0).any() or not np.array_equal(p[request.sources], request.sources):
        raise BackendError("backend did not preserve sources")
    layers, height, width = request.mask.shape
    plane = height * width
    sources = np.zeros(d.size, dtype=np.bool_)
    sources[request.sources] = True
    for start in range(0, d.size, 65536):
        _deadline(request.deadline)
        ids = np.arange(start, min(start + 65536, d.size))
        ids = ids[np.isfinite(d[ids])]
        layer, rem = np.divmod(ids, plane)
        y, x = np.divmod(rem, width)
        pred = p[ids]
        q, other = np.divmod(pred, plane)
        a, b = np.divmod(other, width)
        costs = np.full(len(ids), np.nan)
        for dy, dx, cost in request.steps:
            costs[(q == layer) & (y == a + dy) & (x == b + dx)] = cost
            inside = (y + dy >= 0) & (y + dy < height) & (x + dx >= 0) & (x + dx < width)
            origin = ids[inside]
            dest = origin + dy * width + dx
            conducting = occupied[dest]
            origin, dest = origin[conducting], dest[conducting]
            proposed = d[origin] + cost
            if ((d[dest] > proposed) & ~np.isclose(d[dest], proposed, rtol=1e-10, atol=1e-10)).any():
                raise BackendError("backend relaxation incomplete: permitted move lowers a distance")
        if layers == 2:
            costs[(q != layer) & (other == rem) & request.links[y, x]] = request.transition_cost
            origin = ids[request.links[y, x]]
            dest = (1 - origin // plane) * plane + origin % plane
            conducting = occupied[dest]
            origin, dest = origin[conducting], dest[conducting]
            proposed = d[origin] + request.transition_cost
            if ((d[dest] > proposed) & ~np.isclose(d[dest], proposed, rtol=1e-10, atol=1e-10)).any():
                raise BackendError("backend relaxation incomplete: layer move lowers a distance")
        costs[sources[ids]] = 0
        if (not occupied[pred].all()
                or not np.isclose(d[ids], d[pred] + costs, rtol=1e-10, atol=1e-10).all()):
            raise BackendError("invalid predecessor edge/cost")
    # Bellman inequalities alone allow fabricated disconnected zero-cost
    # cycles. Pointer doubling proves every finite predecessor chain has a root
    # in the actual source set, including cells never requested as targets.
    roots = p.copy()
    for _ in range(d.size.bit_length()):
        changed = False
        for start in range(0, d.size, 65536):
            _deadline(request.deadline)
            chunk = roots[start:start + 65536]
            finite = chunk >= 0
            old = chunk[finite]
            new = roots[old]
            changed |= bool((new != old).any())
            chunk[finite] = new
        if not changed:
            break
    for start in range(0, d.size, 65536):
        _deadline(request.deadline)
        chunk = roots[start:start + 65536]
        if not sources[chunk[chunk >= 0]].all():
            raise BackendError("predecessor chain does not end at a source")
    return d, p


def _trace(c, d, parent, request):
    source_set = set(map(int, request.sources))
    plane = request.mask.shape[1] * request.mask.shape[2]
    width = request.mask.shape[2]
    steps = {(dy, dx): cost for dy, dx, cost in request.steps}
    out, seen = [], set()
    while True:
        if len(out) % 1024 == 0:
            _deadline(request.deadline)
        if c in seen:
            raise BackendError("predecessor cycle does not end at a source")
        seen.add(c)
        out.append(c)
        if c in source_set:
            return out
        n = int(parent[c])
        if n < 0 or n >= d.size or not request.mask.ravel()[n]:
            raise BackendError("predecessor is not occupied")
        l, rem = divmod(c, plane)
        q, other = divmod(n, plane)
        y, x = divmod(rem, width)
        a, b = divmod(other, width)
        cost = (steps.get((y - a, x - b)) if l == q else
                request.transition_cost if rem == other and request.links[y, x] else None)
        if cost is None or not math.isclose(d[n] + cost, d[c], rel_tol=1e-10, abs_tol=1e-10):
            raise BackendError("invalid predecessor edge/cost")
        c = n


def _load(value, budgets):
    if isinstance(value, (str, Path)):
        with open(value, "rb") as stream:
            raw = stream.read(budgets.max_input_bytes + 1)
        if len(raw) > budgets.max_input_bytes:
            raise BudgetExceeded("JSON input exceeds max_input_bytes")
        return json.loads(raw), hashlib.sha256(raw).hexdigest()
    raw = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    if len(raw) > budgets.max_input_bytes:
        raise BudgetExceeded("JSON input exceeds max_input_bytes")
    return value, hashlib.sha256(raw).hexdigest()


def _unwrap(value):
    if isinstance(value, dict) and value.get("schema") == "kai.pcb-result/1":
        validate_result(value)
        if (not value["ok"] or value["completeness"] != "complete"
                or value["schema_version"] != "kai.pcb-geometry/1"):
            raise ContractError("/geometry", "a complete, successful geometry envelope is required")
        return value["data"]
    return value


def _load_geometry(value, budgets):
    if isinstance(value, Snapshot):
        expected = _unwrap(value.result)
        if value.geometry_path is None:
            raise ContractError("/geometry_path", "complete Snapshot requires a geometry path")
        geometry, digest = _load(value.geometry_path, budgets)
        geometry = _unwrap(geometry)
        if geometry != expected:
            raise ContractError("/geometry_path", "geometry file differs from Snapshot envelope")
        return geometry, digest
    geometry, digest = _load(value, budgets)
    return _unwrap(geometry), digest


def _compute(geometry, spec, paths, backend, budgets, deadline, send):
    geometry, digest = _load_geometry(geometry, budgets)
    spec, query_digest = _load(spec, budgets)
    hashes = {"geometry": digest, "queries": query_digest}
    send(("metadata", hashes, spec))
    validate_geometry(geometry)
    hashes.update(geometry["provenance"]["input_hashes"])
    send(("metadata", hashes, spec))
    _validate_spec(spec, geometry)
    raster = _Raster(geometry, spec, budgets, deadline)
    res, model = spec["resolution"], spec["model"]
    steps = ((1, 0, res), (-1, 0, res), (0, 1, res), (0, -1, res))
    effective = spec["transition_cost"]
    if model == MODELS[1]:
        steps += ((1, 1, res * 1.5), (1, -1, res * 1.5),
                  (-1, 1, res * 1.5), (-1, -1, res * 1.5))
        effective = round(effective / res * 2) * res / 2
    if not math.isfinite(effective):
        raise ContractError("/transition_cost", "effective transition cost overflow")
    metadata = {"name": backend.name, "provenance": backend.provenance}
    if not isinstance(metadata["name"], str) or not metadata["name"] or not isinstance(metadata["provenance"], dict):
        raise BackendError("backend name must be nonempty text and provenance a JSON object")
    data = {
        "model": model, "model_version": model + "/1", "units": "mm",
        "raster": {"origin": spec["window"][:2], "resolution": res,
                   "shape": list(raster.shape), "layers": spec["layers"],
                   "cell_centres": "origin + (index + 0.5) * resolution",
                   "estimated_bytes": raster.estimated_bytes},
        "window": spec["window"], "fill_provenance": {
            "selected": spec["fills"], **geometry["provenance"]},
        "transition_rules": {
            "selection": "nearest-shared-cell-in-disk" if model == MODELS[0] else "containing-position-cell",
            "tie_break": "row-major", "plating": "physical plated pads and actual via spans only",
            "requested_cost_mm": spec["transition_cost"], "effective_cost_mm": effective,
            "cost_quantization": "none" if model == MODELS[0] else "half-cell, ties-to-even",
            "link_count": int(raster.links.sum()),
            "barrel_projection": "restore physical plated drill apertures; preserve other holes"},
        "motion": {"neighbours": 4 if model == MODELS[0] else 8,
                   "diagonal_cost_cells": None if model == MODELS[0] else 1.5,
                   "diagonal_legality": "none" if model == MODELS[0] else "destination-only (legacy corner cutting)"},
        "backend": metadata,
        "queries": [],
    }
    raster.mask.flags.writeable = raster.links.flags.writeable = False
    for query in spec["queries"]:
        _deadline(deadline)
        source_parts, source_meta = zip(*(raster.endpoint(s) for s in query["sources"]))
        sources = np.unique(np.concatenate(source_parts))
        sources.flags.writeable = False
        targets = [raster.endpoint(t) for t in query["targets"]]
        request = KernelRequest(raster.mask, raster.links, sources, steps, effective,
                                deadline, budgets.max_queue)
        solved = backend.solve(request)
        d, parent = _validated_result(solved, request)
        output = {"sources": list(source_meta), "targets": []}
        for cells, meta in targets:
            reachable = cells[np.isfinite(d[cells])]
            target = {**meta, "distance_mm": None}
            if not len(sources):
                target["status"] = "empty_sources"
            elif len(cells) and not len(reachable):
                target["status"] = "disconnected"
            if len(reachable):
                c = int(reachable[np.argmin(d[reachable])])
                # Validate the entire selected chain even when paths are not
                # requested: a corrupt backend cannot invent a finite answer.
                chain = _trace(c, d, parent, request)
                target.update(status="reachable", distance_mm=float(d[c]))
                if paths:
                    points = []
                    for cell in chain:
                        l, remainder = divmod(cell, raster.shape[1] * raster.shape[2])
                        y, x = divmod(remainder, raster.shape[2])
                        points.append([raster.layers[l], float(raster.xs[x]), float(raster.ys[y])])
                    target["path"] = points
            elif paths:
                target["path"] = None
            output["targets"].append(target)
        data["queries"].append(output)
    _deadline(deadline)
    return data


def _envelope(started, budgets, paths, *, hashes=None, spec=None, backend=None, data=None,
              completeness="complete", errors=()):
    return result_envelope(
        schema_version=VERSION, model_version=VERSION, tool_version=VERSION,
        input_hashes=hashes or {"geometry": None, "queries": None},
        parameters={"query": spec if isinstance(spec, dict) else {}, "paths": paths,
                    "budgets": asdict(budgets), "backend": backend},
        elapsed_s=time.monotonic() - started, data=data, completeness=completeness,
        errors=errors, warnings=["Diagnostic legacy raster metric, not electrical return-current simulation."])


def _execute(geometry, spec, paths, backend, budgets, started, backend_spec=None):
    """Worker-side execution and error envelope; also the kernel test seam."""
    deadline = started + budgets.timeout_s
    metadata = {"backend": backend_spec}

    def record(message):
        metadata.update(hashes=message[1], spec=message[2])

    try:
        data = _compute(geometry, spec, paths, backend, budgets, deadline, record)
        result = _envelope(started, budgets, paths, data=data, **metadata)
    except Exception as exc:
        state = ("timed_out" if isinstance(exc, BudgetExceeded) and time.monotonic() >= deadline
                 else "incomplete" if isinstance(exc, BudgetExceeded) else "error")
        result = _envelope(started, budgets, paths, completeness=state, **metadata,
                           errors=[{"path": getattr(exc, "path", "/geodesic"), "reason": str(exc)}])
    return result


def _json_bytes(value, budgets, deadline):
    """One capped serialization of plain JSON values; never invoke user hooks."""
    active = set()

    def plain(v):
        _deadline(deadline)
        kind = type(v)
        if kind in (str, int, float, bool, type(None)):
            if kind is str and len(v) > budgets.max_input_bytes:
                raise BudgetExceeded("JSON input exceeds max_input_bytes")
            return
        if kind not in (dict, list):
            raise ContractError("/input", "expected plain JSON values")
        if id(v) in active:
            raise ContractError("/input", "cyclic JSON input")
        active.add(id(v))
        if kind is dict:
            for key, item in v.items():
                if type(key) is not str:
                    raise ContractError("/input", "JSON object keys must be strings")
                plain(key)
                plain(item)
        else:
            for item in v:
                plain(item)
        active.remove(id(v))

    plain(value)
    data = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    for chunk in encoder.iterencode(value):
        _deadline(deadline)
        encoded = chunk.encode("utf8")
        if len(data) + len(encoded) > budgets.max_input_bytes:
            raise BudgetExceeded("JSON input/transport exceeds max_input_bytes")
        data.extend(encoded)
    _deadline(deadline)
    return bytes(data)


def _backend_spec(value):
    """Validate a backend spec; any object is refused before attribute access."""
    if value is None:
        return {"name": "python"}
    if type(value) is not dict:
        raise ContractError("/backend", "expected a backend spec object; backend instances are refused")
    name = value.get("name")
    if type(name) is not str or name not in ("python", "native"):
        raise ContractError("/backend/name", "expected python or native")
    if name == "native":
        from .pcb_native import native_spec
        return native_spec(value)
    _object(value, ("name",), path="/backend")
    return {"name": "python"}


def _construct(spec, work):
    """Build the worker's backend from its validated spec, never from an object."""
    if spec["name"] == "python":
        return PythonBackend()
    from .pcb_native import NativeBackend
    return NativeBackend(spec["build_record"], record_sha256=spec["build_record_sha256"], work=work)


def _stdio_worker():
    """Private JSON-only worker entry; backend objects never cross the pipe."""
    output = sys.stdout.buffer
    sys.stdout = sys.stderr
    request = json.load(sys.stdin)
    budgets = Budgets(**request["budgets"])
    started, paths, spec = request["started"], request["paths"], request["backend"]
    deadline = started + budgets.timeout_s
    try:
        _deadline(deadline)
        geometry = request["geometry_path"]
        if request["snapshot"]:
            envelope, _ = _load(geometry, budgets)
            geometry = Snapshot(Path(geometry).parent, envelope,
                                Path(request["snapshot_path"]) if request["snapshot_path"] is not None else None)
        backend = _construct(spec, Path(request["work"]))
        result = _execute(geometry, request["queries"], paths, backend, budgets, started, spec)
        raw = _json_bytes(result, budgets, deadline)
    except Exception as exc:
        state = ("timed_out" if time.monotonic() >= deadline
                 else "incomplete" if isinstance(exc, BudgetExceeded) else "error")
        result = _envelope(started, budgets, paths, backend=spec, completeness=state,
                           errors=[{"path": getattr(exc, "path", "/geodesic"), "reason": str(exc)}])
        # The small failure envelope must still be deliverable when an input
        # size limit or deadline has already expired.
        raw = json.dumps(result, allow_nan=False).encode("utf8")
    output.write(raw)
    output.flush()


def _remove(folder):
    """Delete the call's work folder once its worker tree has exited.

    A terminated job member can release file handles a few ms after it leaves
    the job (N measured ~2 ms), so OS errors are retried for at most one
    second; a persistent failure is reported, never ignored.
    """
    limit = time.monotonic() + 1
    while True:
        try:
            shutil.rmtree(folder)
            return
        except OSError:
            if time.monotonic() >= limit:
                raise
            time.sleep(.01)


def geodesic(geometry, queries, *, run, paths=False, backend=None, budgets=Budgets()):
    """Compute in a supervised interpreter; return a JSON-safe P1 envelope.

    run is the project Run whose tmp/ receives the call's work folder; backend
    is a spec (module docstring), never an object. Invalid budget arguments
    raise ContractError; run/input/spec/backend failures produce non-ok
    envelopes. A timed-out input load may have unknown input hashes (null),
    never fabricated hashes. Returned distances are unrounded; historical
    display used 2 decimals.
    """
    started = time.monotonic()
    if not isinstance(budgets, Budgets):
        raise ContractError("/budgets", "expected Budgets")
    for key, value in asdict(budgets).items():
        _positive(value, "/budgets/" + key)
        if key != "timeout_s" and not isinstance(value, int):
            raise ContractError("/budgets/" + key, "expected integer")
    if not isinstance(paths, bool):
        raise ContractError("/paths", "expected boolean")
    deadline = started + budgets.timeout_s
    process = tree = folder = backend_spec = None
    try:
        backend_spec = _backend_spec(backend)
        _deadline(deadline)
        from .pcb_io import allocate_temp
        folder = allocate_temp(run, "pcb-geodesic")
        is_snapshot = type(geometry) is Snapshot
        snapshot_path = geometry.geometry_path if is_snapshot else None
        value = geometry.result if is_snapshot else geometry
        if type(value) is dict:
            geometry_path = folder / "geometry.json"
            geometry_path.write_bytes(_json_bytes(value, budgets, deadline))
        elif type(value) in (str, type(Path())):
            geometry_path = Path(value).absolute()
        else:
            raise ContractError("/geometry", "expected geometry JSON, a path or Snapshot")
        if type(queries) is type(Path()):
            queries = str(queries.absolute())
        if snapshot_path is not None and type(snapshot_path) not in (str, type(Path())):
            raise ContractError("/geometry_path", "expected a plain path")
        payload = _json_bytes({
            "geometry_path": str(geometry_path), "snapshot": is_snapshot,
            "snapshot_path": str(snapshot_path) if snapshot_path is not None else None,
            "queries": queries, "backend": backend_spec, "work": str(folder), "paths": paths,
            "budgets": asdict(budgets), "started": started,
        }, budgets, deadline)
        _deadline(deadline)
        from . import core, job_process, operation_context
        op = operation_context.current()
        env = core.tool_env({
            "PYTHONPATH": os.pathsep.join(str(Path(p or ".").resolve()) for p in sys.path),
            "TEMP": str(folder), "TMP": str(folder), "TMPDIR": str(folder),
        })
        run_res = job_process.run_supervised(
            [sys.executable, "-c", "from kai.pcb_geodesic import _stdio_worker; _stdio_worker()"],
            env=env, timeout=max(0, deadline - time.monotonic()),
            cancel_check=op.cancel_check if op is not None else None,
            stdin_bytes=payload, temp_dir=folder,
        )
        if run_res.timed_out:
            raise subprocess.TimeoutExpired("pcb_geodesic", budgets.timeout_s)
        if run_res.cancelled:
            raise BackendError("geodesic worker cancelled")
        _deadline(deadline)
        raw, stderr = run_res.stdout, run_res.stderr
        if run_res.returncode:
            raise BackendError(f"worker exited {run_res.returncode}: {stderr.decode('utf8', errors='replace')}")
        if len(raw) > budgets.max_input_bytes:
            raise BudgetExceeded("result transport exceeds max_input_bytes")
        result = json.loads(raw)
        _deadline(deadline)
    except Exception as exc:
        state = ("timed_out" if time.monotonic() >= deadline or isinstance(exc, subprocess.TimeoutExpired)
                 else "incomplete" if isinstance(exc, BudgetExceeded) else "error")
        result = _envelope(started, budgets, paths, backend=backend_spec, completeness=state,
                           errors=[{"path": getattr(exc, "path", "/geodesic"), "reason": str(exc)}])
    finally:
        problems = []
        try:
            if tree is not None:
                tree.close()
            elif process is not None:
                process.kill()
                process.wait(timeout=1)
        except Exception as exc:
            problems.append(f"worker termination: {exc}")
        if process is not None:
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        if folder is not None:
            try:
                _remove(folder)
            except Exception as exc:
                problems.append(f"work folder {folder} was not removed: {exc}")
        if problems:
            result = _envelope(started, budgets, paths, backend=backend_spec, completeness="error",
                               errors=[{"path": "/cleanup", "reason": "; ".join(problems)}])
    if result["ok"] and time.monotonic() >= deadline:
        result = _envelope(started, budgets, paths, backend=backend_spec, completeness="timed_out",
                           errors=[{"path": "/budgets/timeout_s", "reason": "deadline exceeded during cleanup"}])
    result["elapsed_s"] = time.monotonic() - started
    return result
