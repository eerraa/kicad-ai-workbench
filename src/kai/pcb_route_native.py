"""Native routing kernel adapter: one routing job on a prepared multi-layer grid.

route(problem, backend=spec, work=folder, budgets=...) validates a RouteProblem,
encodes it as kai.route-wire/2, runs the pinned MSVC x64 kernel through the
shared native mechanism and returns a RouteResult whose path has passed an
independent validation against the problem. scripts/pcb_native/route.c
documents the wire format and the exact move, cost and tie rules; this module
repeats the rules only to check returned paths, never to search.

- Selection: backend is the validated spec {"name": "native", "build_record":
  absolute path, "build_record_sha256": hex} (pcb_native.native_spec); the
  record must be a kai.pcb-native-build/2 build of the route operation
  (pcb_native.BuildRecord, rechecked before the run). Nothing is built,
  discovered or chosen automatically; there is no Python twin of the router.
- Supervision: the kernel runs under build.run_contained (Job Object, process
  tree ended at exit or timeout); its transfer files go through
  pcb_native.transfer inside a new subfolder of the caller's work folder,
  removed afterwards. One deadline, budgets.timeout_s from the call's start,
  covers validation, encoding, transfer, the kernel, decoding and the path
  check; a result completed after it is a deadline failure.
- Outcomes: status "routed" (steps, cost), "no_path", "budget_exceeded",
  "deadline" or "invalid_input" (error = {"path", "reason"}). An invalid
  backend spec or budgets raises ContractError; an unfit build record, a
  kernel, protocol or transfer failure, or a returned path that fails
  validation raises BackendError and is never reported as a routing outcome.

Grid conventions: arrays are indexed [layer, y, x] (via_cells [y, x]), x grows
east and y south. Directions 0..7 are E, NE, N, NW, W, SW, S, SE; NONE (8) is
the state without a direction (a start without one, or just after a via).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import struct
import tempfile
import time
from typing import NamedTuple

import numpy as np
from kai.pcb_native.build import OPERATIONS, ToolTimeout

from . import core, job_process, operation_context
from .pcb_contract import ContractError
from .pcb_geodesic import BackendError
from .pcb_native import BuildRecord, DeadlineExceeded, native_spec, remaining, remove_folder, transfer


def run_contained(command, *, name, folder, env, timeout):
    """Run the route kernel under the unified Job Object supervisor with isolated env."""
    op = operation_context.current()
    isolated = core.tool_env({"TMP": str(folder), "TEMP": str(folder), "TMPDIR": str(folder),
                              **(env or {})})
    result = job_process.run_supervised(
        command, cwd=folder, env=isolated, timeout=timeout,
        cancel_check=op.cancel_check if op is not None else None,
        temp_dir=folder,
    )
    if result.timed_out:
        raise ToolTimeout(f"{name} timed out after {timeout} s")
    if result.cancelled:
        raise BackendError(f"{name} cancelled")
    return result.returncode, result.stdout, result.stderr


DIRECTIONS = ("E", "NE", "N", "NW", "W", "SW", "S", "SE")
DX = (1, 1, 0, -1, -1, -1, 0, 1)
DY = (0, -1, -1, -1, 0, 1, 1, 1)
NONE = 8
NO_START = -1
STATES = 9
LIMITS = OPERATIONS["route"]["limits"]
MAX_COST = LIMITS["max_cost"]
HEADER = struct.Struct("<8sIIqqqQQQqqqQQQQdQQ")
RESULT = struct.Struct("<8sIIQqQ")
CHUNK = 65536
_MOVES = {(dx, dy): n for n, (dx, dy) in enumerate(zip(DX, DY))}


@dataclass(frozen=True)
class RouteBudgets:
    """Caller ceilings, each at most the kernel's compiled limit.

    max_cells counts layers x rows x columns; max_queue bounds pending open
    entries, max_expansions expanded states, max_path returned steps and
    max_bytes the kernel's whole allocation and the encoded request.
    max_labels includes retired labels retained for immutable path ancestry.
    """

    max_cells: int = 4_000_000
    max_queue: int = 4_000_000
    max_expansions: int = 50_000_000
    max_path: int = 1_000_000
    max_bytes: int = 1024 ** 3
    timeout_s: float = 120.0
    max_labels: int = 4_000_000


GRID_EFFORT_MIN, GRID_EFFORT_MAX = 1, 8
# route.c:287-288: cells*8 + plane + cells*10*8 + labels*48 + queue*40 + max_path*8 <= max_bytes
_CELL_AND_STATE_BYTES, _LABEL_AND_QUEUE_BYTES, _INT64_BYTES = 88, 88, 8


def check_grid_effort(effort: int) -> int:
    if type(effort) is not int or not (GRID_EFFORT_MIN <= effort <= GRID_EFFORT_MAX):
        raise ContractError("/grid_effort", f"expected an integer in {GRID_EFFORT_MIN}..{GRID_EFFORT_MAX}")
    return effort


def effort_budgets(effort: int = 1, *, cells: int | None = None, plane: int | None = None,
                   timeout_s: float = RouteBudgets.timeout_s, max_expansions: int | None = None) -> RouteBudgets:
    """Scale RouteBudgets by grid effort (1..8), fitting labels == queue inside the kernel memory cap."""
    n, base = check_grid_effort(effort), RouteBudgets()
    max_cells = min(base.max_cells * n, LIMITS["max_cells"])
    max_bytes = LIMITS["max_bytes"] if n > 1 else base.max_bytes
    target_q = min(base.max_labels * n, LIMITS["max_labels"], LIMITS["max_queue"])
    if cells is not None:
        fixed = cells * _CELL_AND_STATE_BYTES + (cells if plane is None else plane) + base.max_path * _INT64_BYTES
        target_q = max(1, min(target_q, (max_bytes - fixed) // _LABEL_AND_QUEUE_BYTES))
    expansions = base.max_expansions * n if max_expansions is None else max_expansions
    return RouteBudgets(max_cells=max_cells, max_queue=target_q, max_expansions=expansions,
                        max_path=base.max_path, max_bytes=max_bytes, timeout_s=timeout_s, max_labels=target_q)


@dataclass(frozen=True, eq=False)
class RouteProblem:
    """One routing job on a grid of L layers x H rows x W columns.

    blocked: bool[L,H,W]; the path never occupies a blocked cell, and a
        diagonal move needs both side cells (same layer) unblocked.
    allowed: uint8[L,H,W]; bit d lets a move in direction d leave and enter
        the cell: 0 is a keepout, a straight corridor keeps only its own
        directions (both senses, or one for a directed corridor).
    soft_cost: integer[L,H,W] in 0..MAX_COST, added when a move enters the cell.
    starts: integer[L,H,W]; NO_START, or the state a start begins in: the
        direction 0..7 the path arrives with (limits and prices its first
        turn), or NONE.
    goals: bool[L,H,W]; the search ends at the first goal cell it expands.
        Starts and goals must be unblocked; each needs at least one cell.
    via_cells: uint8[H,W]; bit k lets via kind k sit in the cell.
    via_kinds: at most 8 (layer_a, layer_b, cost), layer_a < layer_b,
        unique pairs; a via lands unblocked, costs cost and leaves NONE.
    step_costs: per layer (orthogonal, diagonal), each 1..MAX_COST.
    bend_costs: costs of a 45, 90 and 135 degree turn, None = forbidden;
        180 degrees is always forbidden, straight on and turns from NONE
        are free.
    max_vias: nonnegative physical via maximum; None explicitly preserves
        uncapped adapter callers. Consecutive layer changes at one node
        count once, including when the initial start direction is NONE.
    All costs are integers in 0..MAX_COST; a move costs its layer's step
    cost + its bend cost + the entered cell's soft cost.
    """

    blocked: np.ndarray
    allowed: np.ndarray
    soft_cost: np.ndarray
    starts: np.ndarray
    goals: np.ndarray
    via_cells: np.ndarray
    via_kinds: tuple
    step_costs: tuple
    bend_costs: tuple
    # None preserves uncapped adapter callers; jobs always pass their physical
    # cap. Consecutive layer changes at one node consume one physical via.
    max_vias: int | None = None


class RouteStep(NamedTuple):
    """One path step; direction is the move into the cell, NONE after a via,
    and the start state at the first step."""

    layer: int
    y: int
    x: int
    direction: int


@dataclass(frozen=True)
class RouteResult:
    """status: "routed", "no_path", "budget_exceeded", "deadline" or
    "invalid_input". steps and cost only when routed; expansions when the
    kernel finished; error {"path", "reason"} for the three failures;
    provenance is the pinned build record that ran (or would have run)."""

    status: str
    provenance: dict
    elapsed_s: float
    steps: tuple = ()
    cost: int | None = None
    expansions: int | None = None
    error: dict | None = None


class _Failure(Exception):
    """A typed routing outcome raised inside the solve, returned by route()."""

    def __init__(self, status, path, reason):
        super().__init__(reason)
        self.status, self.path = status, path

    def error(self):
        notes = getattr(self, "__notes__", ())
        return {"path": self.path, "reason": "; ".join((str(self), *notes))}


def _integer(value):
    return type(value) is int


def _budgets(budgets):
    if type(budgets) is not RouteBudgets:
        raise ContractError("/budgets", "expected RouteBudgets")
    for key, limit in (("max_cells", LIMITS["max_cells"]), ("max_queue", LIMITS["max_queue"]),
                       ("max_expansions", 2 ** 63 - 1), ("max_path", LIMITS["max_path"]),
                       ("max_bytes", LIMITS["max_bytes"]), ("max_labels", LIMITS["max_labels"])):
        value = getattr(budgets, key)
        if not _integer(value) or not 1 <= value <= limit:
            raise ContractError("/budgets/" + key, f"expected an integer in 1..{limit}")
    timeout = budgets.timeout_s
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ContractError("/budgets/timeout_s", "expected a finite positive number")


def _invalid(path, reason):
    raise _Failure("invalid_input", path, reason)


def _validate(problem, budgets):
    """Check every field (invalid_input) and the grid size (budget_exceeded)."""
    if type(problem) is not RouteProblem:
        _invalid("/problem", "expected RouteProblem")
    if problem.max_vias is not None and (not _integer(problem.max_vias) or problem.max_vias < 0):
        _invalid("/max_vias", "expected a nonnegative integer or None (uncapped)")
    blocked = problem.blocked
    if not isinstance(blocked, np.ndarray) or blocked.dtype != np.bool_ or blocked.ndim != 3:
        _invalid("/blocked", "expected a bool array [layer, y, x]")
    layers, height, width = blocked.shape
    if not 1 <= layers <= LIMITS["max_layers"] or height < 1 or width < 1:
        _invalid("/blocked", f"expected 1..{LIMITS['max_layers']} layers of nonempty rows and columns")
    cells = layers * height * width
    if cells > budgets.max_cells:
        raise _Failure("budget_exceeded", "/budgets/max_cells",
                       f"grid has {cells} cells; max_cells={budgets.max_cells}")
    for name, accepted, kind, shape in (
            ("allowed", lambda d: d == np.uint8, "uint8", blocked.shape),
            ("soft_cost", lambda d: d.kind in "iu", "integer", blocked.shape),
            ("starts", lambda d: d.kind == "i", "signed integer", blocked.shape),
            ("goals", lambda d: d == np.bool_, "bool", blocked.shape),
            ("via_cells", lambda d: d == np.uint8, "uint8", blocked.shape[1:])):
        value = getattr(problem, name)
        if not isinstance(value, np.ndarray) or not accepted(value.dtype) or value.shape != shape:
            _invalid("/" + name, f"expected a {kind} array of shape {shape}")
    steps = problem.step_costs
    if not isinstance(steps, (tuple, list)) or len(steps) != layers:
        _invalid("/step_costs", "expected one (orthogonal, diagonal) pair per layer")
    for k, pair in enumerate(steps):
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or not all(_integer(c) and 1 <= c <= MAX_COST for c in pair)):
            _invalid(f"/step_costs/{k}", f"expected two integer costs in 1..{MAX_COST}")
    bends = problem.bend_costs
    if (not isinstance(bends, (tuple, list)) or len(bends) != 3
            or not all(c is None or (_integer(c) and 0 <= c <= MAX_COST) for c in bends)):
        _invalid("/bend_costs", f"expected 45, 90 and 135 degree costs in 0..{MAX_COST} or None")
    kinds = problem.via_kinds
    if not isinstance(kinds, (tuple, list)) or len(kinds) > LIMITS["max_via_kinds"]:
        _invalid("/via_kinds", f"expected at most {LIMITS['max_via_kinds']} via kinds")
    pairs = set()
    for k, kind in enumerate(kinds):
        if (not isinstance(kind, (tuple, list)) or len(kind) != 3 or not all(map(_integer, kind))
                or not 0 <= kind[0] < kind[1] < layers or not 0 <= kind[2] <= MAX_COST
                or (kind[0], kind[1]) in pairs):
            _invalid(f"/via_kinds/{k}", "expected a unique (layer_a, layer_b, cost) with layer_a < layer_b")
        pairs.add((kind[0], kind[1]))
    if problem.soft_cost.min() < 0 or problem.soft_cost.max() > MAX_COST:
        _invalid("/soft_cost", f"expected costs in 0..{MAX_COST}")
    if problem.starts.min() < NO_START or problem.starts.max() > NONE:
        _invalid("/starts", "expected NO_START, a direction 0..7 or NONE")
    begins = problem.starts != NO_START
    if not begins.any():
        _invalid("/starts", "expected at least one start cell")
    if not problem.goals.any():
        _invalid("/goals", "expected at least one goal cell")
    if np.logical_and(begins, blocked).any():
        _invalid("/starts", "a start cell is blocked")
    if np.logical_and(problem.goals, blocked).any():
        _invalid("/goals", "a goal cell is blocked")
    if (problem.via_cells >> len(kinds)).any():
        _invalid("/via_cells", "a via bit names no via kind")


def _encode(problem, budgets, deadline):
    """kai.route-wire/2 request bytes, bounded by max_bytes before allocation."""
    layers, height, width = problem.blocked.shape
    plane = height * width
    cells = layers * plane
    kinds = len(problem.via_kinds)
    size = HEADER.size + 16 * layers + 24 * kinds + 8 * cells + plane
    if size > budgets.max_bytes:
        raise _Failure("budget_exceeded", "/budgets/max_bytes",
                       f"encoded request needs {size} bytes; max_bytes={budgets.max_bytes}")
    data = bytearray(size)
    view, offset = memoryview(data), 0
    bends = [-1 if cost is None else cost for cost in problem.bend_costs]
    parts = [HEADER.pack(b"KAIRTQ2\0", 2, HEADER.size, layers, height, width, cells, plane, kinds,
                         *bends, budgets.max_queue, budgets.max_expansions, budgets.max_path,
                         budgets.max_bytes, remaining(deadline),
                         # Any representable path is shorter than this wire
                         # ceiling; large job maxima remain valid, not uncapped.
                         2 ** 64 - 1 if problem.max_vias is None else min(problem.max_vias, 2 ** 64 - 2),
                         budgets.max_labels),
             *(struct.pack("<qq", *pair) for pair in problem.step_costs),
             *(struct.pack("<qqq", *kind) for kind in problem.via_kinds)]
    for part in parts:
        view[offset:offset + len(part)] = part
        offset += len(part)
    # Chunked, so conversions stay small and the deadline is checked; the
    # bool conversions also canonicalize noncanonical NumPy bool storage.
    for array, convert in ((problem.blocked, lambda c: c.astype(np.uint8)),
                           (problem.allowed, lambda c: c),
                           (problem.soft_cost, lambda c: c.astype("<u4")),
                           (problem.starts, lambda c: (c + 1).astype(np.uint8)),
                           (problem.goals, lambda c: c.astype(np.uint8)),
                           (problem.via_cells, lambda c: c)):
        flat = array.ravel()
        for start in range(0, flat.size, CHUNK):
            remaining(deadline)
            raw = convert(flat[start:start + CHUNK]).tobytes()
            view[offset:offset + len(raw)] = raw
            offset += len(raw)
    view.release()
    remaining(deadline)
    return data


def _decode(raw, budgets):
    """Wire integrity: (states or None, cost, expansions); BackendError on damage."""
    if len(raw) < RESULT.size:
        raise BackendError("native route output is truncated")
    magic, version, status, expansions, cost, steps = RESULT.unpack_from(raw)
    if magic != b"KAIRTR2\0" or version != 2 or status not in (0, 1):
        raise BackendError("native route output header mismatch")
    if expansions > budgets.max_expansions:
        raise BackendError("native route output exceeds the expansion budget")
    if status == 1:
        if cost != -1 or steps or len(raw) != RESULT.size:
            raise BackendError("native route no-path output is inconsistent")
        return None, None, expansions
    if cost < 0 or not 1 <= steps <= budgets.max_path or len(raw) != RESULT.size + 8 * steps:
        raise BackendError("native route path output is inconsistent")
    return np.frombuffer(raw, dtype="<i8", count=steps, offset=RESULT.size).tolist(), cost, expansions


def _path_error(index, reason):
    return BackendError(f"native route path step {index} is invalid: {reason}")


def _validated_path(problem, states, cost, deadline):
    """Recheck a returned path against the problem alone; never trust the search.

    Each step must decode to a cell; the path starts in a start cell's own
    start state, ends in a goal cell, repeats no state, occupies no blocked
    cell, and every step is a legal move (direction state, both cells'
    allowed bits, unblocked diagonal side cells, permitted turn) or a legal
    via (same cell, a declared kind whose bit is set, NONE state). The cost
    recomputed from the problem must equal the reported cost.
    """
    layers, height, width = problem.blocked.shape
    plane = height * width
    if len(set(states)) != len(states):
        raise BackendError("native route path repeats a state")
    steps = []
    for k, state in enumerate(states):
        if not k % CHUNK:
            remaining(deadline)
        if not 0 <= state < layers * plane * STATES:
            raise _path_error(k, "state index outside the grid")
        cell, direction = divmod(state, STATES)
        layer, rest = divmod(cell, plane)
        steps.append(RouteStep(layer, *divmod(rest, width), direction))
    blocked, allowed = problem.blocked, problem.allowed
    first = steps[0]
    if int(problem.starts[first.layer, first.y, first.x]) != first.direction:
        raise _path_error(0, "not a start cell in its start state")
    if blocked[first.layer, first.y, first.x]:
        raise _path_error(0, "blocked cell")
    bends = (0, *problem.bend_costs, None)
    kinds = {(a, b): (k, cost) for k, (a, b, cost) in enumerate(problem.via_kinds)}
    total = used = 0
    in_via = False
    for k, (p, q) in enumerate(zip(steps, steps[1:]), 1):
        if not k % CHUNK:
            remaining(deadline)
        if blocked[q.layer, q.y, q.x]:
            raise _path_error(k, "blocked cell")
        if q.layer == p.layer:
            in_via = False
            n = _MOVES.get((q.x - p.x, q.y - p.y))
            if n is None or q.direction != n:
                raise _path_error(k, "not a neighbour move in its direction state")
            if not (int(allowed[p.layer, p.y, p.x]) >> n) & 1 or not (int(allowed[q.layer, q.y, q.x]) >> n) & 1:
                raise _path_error(k, "direction not allowed in both cells")
            diagonal = bool(DX[n] and DY[n])
            if diagonal and (blocked[p.layer, p.y, q.x] or blocked[p.layer, q.y, p.x]):
                raise _path_error(k, "diagonal move past a blocked side cell")
            bend = 0
            if p.direction != NONE:
                turn = abs(n - p.direction)
                bend = bends[8 - turn if turn > 4 else turn]
                if bend is None:
                    raise _path_error(k, "forbidden turn")
            total += (problem.step_costs[p.layer][diagonal] + bend
                      + int(problem.soft_cost[q.layer, q.y, q.x]))
        else:
            used += not in_via
            in_via = True
            kind = kinds.get((min(p.layer, q.layer), max(p.layer, q.layer)))
            if (q.y, q.x) != (p.y, p.x) or q.direction != NONE or kind is None:
                raise _path_error(k, "not a via of a declared kind")
            if not (int(problem.via_cells[p.y, p.x]) >> kind[0]) & 1:
                raise _path_error(k, "via kind not allowed in this cell")
            total += kind[1]
    if problem.max_vias is not None and used > problem.max_vias:
        raise BackendError(f"native route path uses {used} physical vias; maximum {problem.max_vias}")
    last = steps[-1]
    if not problem.goals[last.layer, last.y, last.x]:
        raise _path_error(len(steps) - 1, "the path does not end in a goal cell")
    if total != cost:
        raise BackendError(f"native route cost {cost} differs from the recomputed cost {total}")
    return tuple(steps)


def _solve(problem, build, work, budgets, deadline):
    """(status, result fields); typed outcomes raise _Failure, faults BackendError."""
    folder = primary = None
    try:
        remaining(deadline)
        _validate(problem, budgets)
        payload = _encode(problem, budgets, deadline)
        binary = build.verify()
        remaining(deadline)
        # Only inside the caller's folder: the caller removes it even when
        # this process is terminated before the cleanup below can run.
        folder = Path(tempfile.mkdtemp(prefix="pcb-route-", dir=work))
        request, output = folder / "request.bin", folder / "result.bin"
        transfer(request, deadline, payload=payload)
        del payload
        code, _, err = run_contained([str(binary), str(request), str(output)], name=binary.name,
                                     folder=folder, env=None, timeout=remaining(deadline))
        message = err.decode("utf-8", errors="replace").strip()
        if code == 3:
            raise _Failure("budget_exceeded", "/budgets", message)
        if code == 5:
            raise _Failure("deadline", "/budgets/timeout_s", message)
        if code:
            raise BackendError(f"native route kernel failed ({code}): {message}")
        states, cost, expansions = _decode(
            transfer(output, deadline, size=RESULT.size + 8 * budgets.max_path), budgets)
        if states is None:
            remaining(deadline)
            return "no_path", {"expansions": expansions}
        steps = _validated_path(problem, states, cost, deadline)
        remaining(deadline)
        return "routed", {"steps": steps, "cost": cost, "expansions": expansions}
    except _Failure as exc:
        primary = exc
        raise
    except (DeadlineExceeded, ToolTimeout) as exc:
        primary = _Failure("deadline", "/budgets/timeout_s", str(exc))
        raise primary from exc
    except BackendError as exc:
        primary = exc
        raise
    except MemoryError as exc:
        primary = _Failure("budget_exceeded", "/budgets/max_bytes", "adapter allocation budget exhausted")
        raise primary from exc
    except Exception as exc:
        primary = BackendError(f"native route execution/protocol failure: {exc}")
        raise primary from exc
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if folder is not None:
            remove_folder(folder, primary)


def route(problem, *, backend, work, budgets=RouteBudgets()):
    """Route one job (module docstring); returns a RouteResult.

    backend: the validated native spec (never an object); work: an existing
    caller-owned folder for this call's transfer subfolder. Raises
    ContractError for an invalid spec or budgets and BackendError for faults.
    """
    started = time.monotonic()
    _budgets(budgets)
    deadline = started + budgets.timeout_s
    spec = native_spec(backend)
    build = BuildRecord(spec["build_record"], record_sha256=spec["build_record_sha256"],
                        operation="route")
    try:
        status, fields = _solve(problem, build, Path(work).absolute(), budgets, deadline)
    except _Failure as failure:
        status, fields = failure.status, {"error": failure.error()}
    return RouteResult(status, json.loads(build.raw), time.monotonic() - started, **fields)
