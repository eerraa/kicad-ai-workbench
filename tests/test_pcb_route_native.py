"""Native routing kernel: tiny synthetic jobs with hand-derived results.

Costs: orthogonal step 10, diagonal 14, 45-degree bend 3, 90 and 135 degree
turns forbidden unless a case says otherwise. Coordinates are (layer, y, x);
directions E, NE, N, NW, W, SW, S, SE = 0..7 with y growing south.
"""
import hashlib
import json
import math
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from kai import pcb_route_native
from kai.pcb_contract import ContractError
from kai.pcb_geodesic import BackendError
from kai.pcb_route_native import NO_START, NONE, RouteBudgets, RouteProblem, RouteStep, route
from kai.pcb_native.build import MsvcUnavailable, ToolTimeout, build, command

E, NE, N, NW, W, SW, S, SE = range(8)


def grid(layers, height, width, *, bends=(3, None, None), steps=None, kinds=()):
    """Fields of an open problem without starts or goals; cases edit the arrays."""
    shape = (layers, height, width)
    return {"blocked": np.zeros(shape, bool), "allowed": np.full(shape, 255, np.uint8),
            "soft_cost": np.zeros(shape, np.uint32), "starts": np.full(shape, NO_START, np.int8),
            "goals": np.zeros(shape, bool), "via_cells": np.zeros(shape[1:], np.uint8),
            "via_kinds": tuple(kinds), "step_costs": tuple(steps or [(10, 14)] * layers),
            "bend_costs": bends}


def path(*steps):
    return tuple(RouteStep(*step) for step in steps)


def wire(*, magic=b"KAIRTQ2\0", version=2, header=144, layers=1, height=1, width=2,
         cells=None, plane=None, kinds=0, bends=(3, -1, -1), queue=10, expansions=100,
         steps=10, memory=2 ** 30, seconds=30., costs=((10, 14),), vias=(), blocked=(0, 0),
         allowed=(255, 255), soft=(0, 0), start=(9, 0), goal=(0, 1), via_cells=(0, 0),
         max_vias=2 ** 64 - 1, labels=10):
    # Independent kai.route-wire/2 fixture, not the adapter's encoder: by
    # default a 1x1x2 grid from cell 0 (no direction) to the goal cell 1.
    cells = layers * height * width if cells is None else cells
    plane = height * width if plane is None else plane
    data = struct.pack("<8sIIqqqQQQqqqQQQQdQQ", magic, version, header, layers, height, width,
                       cells, plane, kinds, *bends, queue, expansions, steps, memory, seconds,
                       max_vias, labels)
    data += b"".join(struct.pack("<qq", *pair) for pair in costs)
    data += b"".join(struct.pack("<qqq", *kind) for kind in vias)
    return (data + bytes(blocked) + bytes(allowed) + struct.pack(f"<{len(soft)}I", *soft)
            + bytes(start) + bytes(goal) + bytes(via_cells))


def result_bytes(states, *, cost, expansions=3, status=0, magic=b"KAIRTR2\0", count=None):
    return (struct.pack("<8sIIQqQ", magic, 2, status, expansions, cost,
                        len(states) if count is None else count)
            + struct.pack(f"<{len(states)}q", *states))


class RouteKernelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        local = ROOT / "tools" / "pcb-native"
        local.mkdir(parents=True, exist_ok=True)
        cls.workspace = tempfile.TemporaryDirectory(prefix="test-route-", dir=local)
        cls.addClassCleanup(cls.workspace.cleanup)
        cls.root = Path(cls.workspace.name).resolve()
        try:
            cls.record = build(cls.root / "build", "route")
        except MsvcUnavailable as exc:
            raise unittest.SkipTest(f"native routing tests require MSVC x64: {exc}") from exc
        cls.spec = cls.native_spec(cls.record)
        cls.metadata = json.loads(cls.record.read_text(encoding="utf-8"))
        cls.binary = Path(cls.metadata["binary"]["path"])

    @staticmethod
    def native_spec(path):
        return {"name": "native", "build_record": str(path),
                "build_record_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="case-", dir=self.root)
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name) / "work"
        self.work.mkdir()

    def solve(self, fields, budgets=RouteBudgets()):
        result = route(RouteProblem(**fields), backend=self.spec, work=self.work, budgets=budgets)
        self.assertEqual(list(self.work.iterdir()), [], "the transfer folder must be removed")
        self.assertEqual(result.provenance, self.metadata)
        return result

    def copy_build(self, **changes):
        """Spec of a consistent relocated copy of the build, with record changes."""
        folder = Path(tempfile.mkdtemp(prefix="build-", dir=self.work.parent))
        binary = folder / self.binary.name
        binary.write_bytes(self.binary.read_bytes())
        record = {**self.metadata, **changes,
                  "binary": {"path": str(binary), "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()},
                  "command": command(self.metadata["compiler"]["path"],
                                     self.metadata["source"]["path"], binary)}
        (folder / "provenance.json").write_text(json.dumps(record), encoding="utf-8")
        return self.native_spec(folder / "provenance.json"), binary

    def assertRouted(self, result, steps, cost, expansions=None):
        self.assertEqual((result.status, result.error), ("routed", None))
        self.assertEqual(result.steps, steps)
        self.assertEqual(result.cost, cost)
        if expansions is not None:
            self.assertEqual(result.expansions, expansions)

    def assertFailed(self, result, status, path=None, reason=""):
        self.assertEqual(result.status, status, result.error)
        self.assertEqual((result.steps, result.cost), ((), None))
        if path is not None:
            self.assertEqual(result.error["path"], path)
        self.assertIn(reason, result.error["reason"])

    def raw(self, data):
        inp, out = self.work.parent / "input", self.work.parent / "output"
        inp.write_bytes(data)
        out.unlink(missing_ok=True)
        result = subprocess.run([str(self.binary), str(inp), str(out)], capture_output=True, timeout=10)
        return (result.returncode, result.stderr.decode("utf-8", errors="replace"),
                out.read_bytes() if out.exists() else None)

    @staticmethod
    def straight(width=5):
        f = grid(1, 1, width)
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 0, width - 1] = True
        return f

    def test_straight_path_cost_and_expansions(self):
        # One state per cell along the row, each entered moving east.
        steps = path(*((0, 0, x, E if x else NONE) for x in range(5)))
        self.assertRouted(self.solve(self.straight()), steps, 40, 5)

    def test_physical_via_cap_keeps_cost_resource_nondominated_paths(self):
        # Cheap prefix uses two vias; the longer zero-via prefix must survive
        # at the merge because a final via is indispensable.
        f = grid(2, 2, 7, bends=(0, 0, 0), kinds=((0, 1, 1),))
        f["blocked"][:] = True
        f["blocked"][0, 0, :4] = False
        f["blocked"][0, 1, [0, 3, 4, 5]] = False
        f["blocked"][1, 1, :4] = False
        f["blocked"][1, 1, 5:] = False
        f["allowed"][:] = (1 << E) | (1 << N) | (1 << W) | (1 << S)
        f["starts"][0, 1, 0] = NONE
        f["goals"][1, 1, 6] = True
        f["via_cells"][1, [0, 3, 5]] = 1
        self.assertEqual(self.solve(f).cost, 63)  # explicit uncapped compatibility default
        f["max_vias"] = 1
        result = self.solve(f)
        self.assertEqual((result.status, result.cost), ("routed", 81))
        f["max_vias"] = 0
        self.assertEqual(self.solve(f).status, "no_path")

    def test_consecutive_layer_changes_count_as_one_physical_via(self):
        f = grid(3, 1, 1, kinds=((0, 1, 1), (1, 2, 1)))
        f["starts"][0, 0, 0] = NONE
        f["goals"][2, 0, 0] = True
        f["via_cells"][:] = 3
        f["max_vias"] = 1
        self.assertRouted(self.solve(f),
                          path((0, 0, 0, NONE), (1, 0, 0, NONE), (2, 0, 0, NONE)), 2)

    def test_octilinear_diagonal_path(self):
        f = grid(1, 3, 3)
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 2, 2] = True
        # Two diagonal steps (28) beat any path with an orthogonal step (>= 37).
        self.assertRouted(self.solve(f), path((0, 0, 0, NONE), (0, 1, 1, SE), (0, 2, 2, SE)), 28, 3)

    def test_turn_limits_and_bend_costs_choose_the_path(self):
        # y\x 0 1 2      S start, G goal, X blocked; (0,0)->(1,1) is a
        #  0  S . .      diagonal past blocked (1,0), so it is illegal.
        #  1  X . .      chamfer E,SE,S,S: 44 + two 45-degree bends
        #  2  X X .      corner  E,E,S,S,S: 50 + one 90-degree turn
        #  3  X X G      E,S,E,S,S: 50 + three 90-degree turns
        def problem(bends):
            f = grid(1, 4, 3, bends=bends)
            for y, x in ((1, 0), (2, 0), (2, 1), (3, 0), (3, 1)):
                f["blocked"][0, y, x] = True
            f["starts"][0, 0, 0] = NONE
            f["goals"][0, 3, 2] = True
            return f
        chamfer = path((0, 0, 0, NONE), (0, 0, 1, E), (0, 1, 2, SE), (0, 2, 2, S), (0, 3, 2, S))
        corner = path((0, 0, 0, NONE), (0, 0, 1, E), (0, 0, 2, E), (0, 1, 2, S), (0, 2, 2, S),
                      (0, 3, 2, S))
        self.assertRouted(self.solve(problem((3, None, None))), chamfer, 50)
        self.assertRouted(self.solve(problem((3, 7, None))), chamfer, 50)  # corner 57
        self.assertRouted(self.solve(problem((10, 1, None))), corner, 51)  # chamfer 64, 3 turns 53

    def test_forbidden_turns_and_reversal_leave_no_path(self):
        # Row 0 open, then column 2 down: only a 90-degree turn at (0,2)
        # reaches the goal ((0,1)->(1,2) passes blocked (1,1)).
        f = grid(1, 3, 3)
        for y, x in ((1, 0), (1, 1), (2, 0), (2, 1)):
            f["blocked"][0, y, x] = True
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 2, 2] = True
        result = self.solve(f)
        self.assertEqual((result.status, result.expansions, result.error), ("no_path", 3, None))
        f["bend_costs"] = (3, 7, None)
        self.assertRouted(self.solve(f), path((0, 0, 0, NONE), (0, 0, 1, E), (0, 0, 2, E),
                                              (0, 1, 2, S), (0, 2, 2, S)), 47, 5)
        # A start arriving eastwards never turns back west, even with 135 allowed.
        f = grid(1, 1, 3, bends=(3, 7, 9))
        f["starts"][0, 0, 1] = E
        f["goals"][0, 0, 0] = True
        result = self.solve(f)
        self.assertEqual((result.status, result.expansions), ("no_path", 2))
        f["starts"][0, 0, 1] = NONE
        self.assertRouted(self.solve(f), path((0, 0, 1, NONE), (0, 0, 0, W)), 10, 2)

    def test_vias_join_declared_layer_pairs_in_via_cells(self):
        # Layer 0 is blocked at x=2, vias fit only at x=1 and x=3, and layer 1
        # steps cost 20: 10 + 25 + 20 + 20 + 25 + 10.
        f = grid(2, 1, 5, steps=((10, 14), (20, 28)), kinds=((0, 1, 25),))
        f["blocked"][0, 0, 2] = True
        f["via_cells"][0, [1, 3]] = 1
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 0, 4] = True
        self.assertRouted(self.solve(f), path(
            (0, 0, 0, NONE), (0, 0, 1, E), (1, 0, 1, NONE), (1, 0, 2, E), (1, 0, 3, E),
            (0, 0, 3, NONE), (0, 0, 4, E)), 110)
        # Only the (0, 2) kind exists: the cheaper layer 1 (80 in total) is
        # never reached, so the path pays 30 + 20 + 20 + 30 on layer 2.
        f = grid(3, 1, 3, steps=((10, 14), (10, 14), (20, 28)), kinds=((0, 2, 30),))
        f["blocked"][0, 0, 1] = True
        f["via_cells"][:] = 1
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 0, 2] = True
        self.assertRouted(self.solve(f), path(
            (0, 0, 0, NONE), (2, 0, 0, NONE), (2, 0, 1, E), (2, 0, 2, E), (0, 0, 2, NONE)), 100)
        # A via never lands on a blocked cell.
        f["blocked"][2, 0, 2] = True
        result = self.solve(f)
        self.assertEqual((result.status, result.expansions), ("no_path", 3))

    def test_keepout_cells_allow_no_move(self):
        f = grid(1, 2, 5)
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 0, 4] = True
        self.assertRouted(self.solve(f), path(*((0, 0, x, E if x else NONE) for x in range(5))), 40)
        # Keepout at (0,2): SE,E,E,NE = 14+13+10+17; the other detours cost 57.
        f["allowed"][0, 0, 2] = 0
        self.assertRouted(self.solve(f), path((0, 0, 0, NONE), (0, 1, 1, SE), (0, 1, 2, E),
                                              (0, 1, 3, E), (0, 0, 4, NE)), 54)

    def test_directed_straight_corridor_crosses_a_keepout_band(self):
        # Row 2 is a keepout band except the corridor cell (2,3), which keeps
        # only its own directions. The path must cross it straight:
        # E,E,SE,S,S,SW,W,W = 10+10+17+13+10+17+13+10.
        def problem(mask, start, goal):
            f = grid(1, 5, 5)
            f["allowed"][0, 2, :] = 0
            f["allowed"][0, 2, 3] = mask
            f["starts"][(0, *start)] = NONE
            f["goals"][(0, *goal)] = True
            return f
        both, south = 1 << N | 1 << S, 1 << S
        down = path((0, 0, 0, NONE), (0, 0, 1, E), (0, 0, 2, E), (0, 1, 3, SE), (0, 2, 3, S),
                    (0, 3, 3, S), (0, 4, 2, SW), (0, 4, 1, W), (0, 4, 0, W))
        up = path((0, 4, 0, NONE), (0, 4, 1, E), (0, 4, 2, E), (0, 3, 3, NE), (0, 2, 3, N),
                  (0, 1, 3, N), (0, 0, 2, NW), (0, 0, 1, W), (0, 0, 0, W))
        self.assertRouted(self.solve(problem(both, (0, 0), (4, 0))), down, 100)
        self.assertRouted(self.solve(problem(south, (0, 0), (4, 0))), down, 100)
        self.assertRouted(self.solve(problem(both, (4, 0), (0, 0))), up, 100)
        self.assertEqual(self.solve(problem(south, (4, 0), (0, 0))).status, "no_path")

    def test_soft_cost_trades_length_for_avoidance(self):
        f = grid(1, 2, 5)
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 0, 4] = True
        f["soft_cost"][0, 0, 2] = 10
        self.assertRouted(self.solve(f), path(*((0, 0, x, E if x else NONE) for x in range(5))), 50)
        f["soft_cost"][0, 0, 2] = 30  # straight 70; the detour of the keepout case 54
        self.assertRouted(self.solve(f), path((0, 0, 0, NONE), (0, 1, 1, SE), (0, 1, 2, E),
                                              (0, 1, 3, E), (0, 0, 4, NE)), 54)

    def test_equal_cost_paths_resolve_deterministically(self):
        # SE,E and E,SE both cost 27. At equal f the open list takes the entry
        # nearer the goal (SE at (1,1), h 10, before E at (0,1), h 14); of the
        # two equal goal entries the lower state, (1,2) entered moving E, wins.
        f = grid(1, 2, 3)
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 1, 2] = True
        expected = path((0, 0, 0, NONE), (0, 1, 1, SE), (0, 1, 2, E))
        for _ in range(2):
            self.assertRouted(self.solve(f), expected, 27, 4)
        f = grid(1, 2, 3)
        f["starts"][0, 1, 0] = NONE
        f["goals"][0, 0, 2] = True
        self.assertRouted(self.solve(f), path((0, 1, 0, NONE), (0, 0, 1, NE), (0, 0, 2, E)), 27, 4)

    def test_start_and_goal_sets_pick_the_cheapest_pair(self):
        f = grid(1, 1, 7)
        f["starts"][0, 0, [0, 6]] = NONE
        f["goals"][0, 0, [3, 4]] = True
        self.assertRouted(self.solve(f), path((0, 0, 6, NONE), (0, 0, 5, W), (0, 0, 4, W)), 20)

    def test_budgets_are_typed_failures_at_hand_derived_boundaries(self):
        # 1x1x5: 5 expansions and steps; request 144+16+40+5 = 205 bytes.
        # Memory: arrays 45, heads 50*8, labels 10*48, heap 10*40, path 10*8 = 1405.
        small = RouteBudgets(max_queue=10, max_path=10)
        steps = path(*((0, 0, x, E if x else NONE) for x in range(5)))
        for budgets, where, reason in (
                (RouteBudgets(max_queue=10, max_path=10, max_expansions=4), "/budgets", "expansion"),
                (RouteBudgets(max_queue=10, max_path=4), "/budgets", "max_path"),
                (RouteBudgets(max_queue=10, max_path=10, max_labels=10, max_bytes=1404), "/budgets", "memory"),
                (RouteBudgets(max_queue=10, max_path=10, max_bytes=204), "/budgets/max_bytes",
                 "205 bytes"),
                (RouteBudgets(max_labels=1), "/budgets", "label"),
                (RouteBudgets(max_cells=4), "/budgets/max_cells", "5 cells")):
            with self.subTest(budgets=budgets):
                self.assertFailed(self.solve(self.straight(), budgets), "budget_exceeded", where, reason)
        for budgets in (RouteBudgets(max_queue=10, max_path=10, max_expansions=5),
                        RouteBudgets(max_queue=10, max_path=5),
                        RouteBudgets(max_queue=10, max_path=10, max_labels=10, max_bytes=1405), small):
            with self.subTest(budgets=budgets):
                self.assertRouted(self.solve(self.straight(), budgets), steps, 40, 5)
        # The tie case holds 4 open entries after its third expansion.
        f = grid(1, 2, 3)
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 1, 2] = True
        self.assertFailed(self.solve(f, RouteBudgets(max_queue=3)), "budget_exceeded", "/budgets", "queue")
        self.assertRouted(self.solve(f, RouteBudgets(max_queue=4)),
                          path((0, 0, 0, NONE), (0, 1, 1, SE), (0, 1, 2, E)), 27, 4)

    def test_deadline_is_a_typed_failure_wherever_it_expires(self):
        self.assertFailed(self.solve(self.straight(), RouteBudgets(timeout_s=1e-9)),
                          "deadline", "/budgets/timeout_s")
        for effect, reason in ((ToolTimeout("route.exe timed out after 1 s"), "timed out"),
                               ((5, b"", b"kai-route: deadline exceeded"), "deadline exceeded")):
            kind = "side_effect" if isinstance(effect, Exception) else "return_value"
            with self.subTest(reason=reason), patch.object(pcb_route_native, "run_contained",
                                                           **{kind: effect}):
                self.assertFailed(self.solve(self.straight()), "deadline", "/budgets/timeout_s", reason)
        # A real search: the goal is walled off, so the kernel would expand
        # every state of the open 700 x 700 grid; the deadline ends the call.
        f = grid(1, 700, 700)
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 699, 699] = True
        f["blocked"][0, [698, 698, 699], [698, 699, 698]] = True
        result = self.solve(f, RouteBudgets(timeout_s=0.5))
        self.assertFailed(result, "deadline", "/budgets/timeout_s")
        self.assertLess(result.elapsed_s, 3)

    def test_kernel_exit_codes_map_to_outcomes_or_errors(self):
        for code, outcome in ((3, "budget_exceeded"), (2, BackendError), (4, BackendError),
                              (0xC0000005, BackendError)):
            with self.subTest(code=code), patch.object(pcb_route_native, "run_contained",
                                                       return_value=(code, b"", b"kai-route: synthetic")):
                if outcome is BackendError:
                    with self.assertRaisesRegex(BackendError, "synthetic"):
                        route(RouteProblem(**self.straight()), backend=self.spec, work=self.work)
                    self.assertEqual(list(self.work.iterdir()), [])
                else:
                    self.assertFailed(self.solve(self.straight()), outcome, "/budgets", "synthetic")

    def test_invalid_problems_are_typed_failures_before_any_run(self):
        def assign(name, value):
            return lambda f: f.update({name: value})

        def cell(name, index, value):
            return lambda f: f[name].__setitem__(index, value)
        cases = (
            ("blocked dtype", assign("blocked", np.zeros((1, 1, 5), np.uint8)), "/blocked"),
            ("blocked rank", assign("blocked", np.zeros((1, 5), bool)), "/blocked"),
            ("33 layers", assign("blocked", np.zeros((33, 1, 5), bool)), "/blocked"),
            ("allowed dtype", assign("allowed", np.full((1, 1, 5), 255, np.int64)), "/allowed"),
            ("soft shape", assign("soft_cost", np.zeros((1, 1, 4), np.uint32)), "/soft_cost"),
            ("unsigned starts", assign("starts", np.zeros((1, 1, 5), np.uint8)), "/starts"),
            ("goals dtype", assign("goals", np.zeros((1, 1, 5), np.uint8)), "/goals"),
            ("via cell shape", assign("via_cells", np.zeros((1, 1, 5), np.uint8)), "/via_cells"),
            ("step cost count", assign("step_costs", ((10, 14), (10, 14))), "/step_costs"),
            ("zero step cost", assign("step_costs", ((0, 14),)), "/step_costs/0"),
            ("float step cost", assign("step_costs", ((10.0, 14),)), "/step_costs/0"),
            ("negative bend", assign("bend_costs", (-1, None, None)), "/bend_costs"),
            ("negative via maximum", assign("max_vias", -1), "/max_vias"),
            ("bool via maximum", assign("max_vias", True), "/max_vias"),
            ("two bends", assign("bend_costs", (3, None)), "/bend_costs"),
            ("via kind order", assign("via_kinds", ((0, 0, 5),)), "/via_kinds/0"),
            ("via kind layer", assign("via_kinds", ((0, 1, 5),)), "/via_kinds/0"),
            ("nine via kinds", assign("via_kinds", ((0, 0, 0),) * 9), "/via_kinds"),
            ("soft above limit", assign("soft_cost", np.full((1, 1, 5), 10 ** 9 + 1)), "/soft_cost"),
            ("negative soft", assign("soft_cost", np.full((1, 1, 5), -1)), "/soft_cost"),
            ("start state 9", cell("starts", (0, 0, 0), 9), "/starts"),
            ("no start", cell("starts", (0, 0, 0), NO_START), "/starts"),
            ("no goal", cell("goals", (0, 0, 4), False), "/goals"),
            ("blocked start", cell("blocked", (0, 0, 0), True), "/starts"),
            ("blocked goal", cell("blocked", (0, 0, 4), True), "/goals"),
            ("via bit without a kind", cell("via_cells", (0, 1), 1), "/via_cells"),
        )
        for label, change, where in cases:
            with self.subTest(label=label), patch.object(pcb_route_native, "run_contained") as run:
                f = self.straight()
                change(f)
                self.assertFailed(self.solve(f), "invalid_input", where)
                run.assert_not_called()
        f = grid(2, 1, 5, kinds=((0, 1, 5), (0, 1, 6)))
        f["starts"][0, 0, 0] = NONE
        f["goals"][0, 0, 4] = True
        self.assertFailed(self.solve(f), "invalid_input", "/via_kinds/1")
        result = route(self.straight(), backend=self.spec, work=self.work)
        self.assertFailed(result, "invalid_input", "/problem")

    def test_returned_paths_are_validated_independently(self):
        # Kernel output replaced after a real request. State = cell*9 + d with
        # cell = (layer*H + y)*W + x; the genuine 1x1x3 answer is [8, 9, 18].
        def problem(layers=1, height=1, width=3, kinds=(), change=None):
            f = grid(layers, height, width, kinds=kinds)
            f["starts"][0, 0, 0] = NONE
            f["goals"][0, height - 1, width - 1] = True
            if change:
                change(f)
            return f
        line = problem()
        cases = (
            (line, b"garbage", "truncated"),
            (line, result_bytes([8, 9, 18], cost=20, magic=b"KAIRTRX\0"), "header"),
            (line, result_bytes([8, 9, 18], cost=20, status=2), "header"),
            (line, result_bytes([8, 9, 18], cost=20, count=4), "inconsistent"),
            (line, result_bytes([8, 9, 18], cost=20) + b"\0", "inconsistent"),
            (line, result_bytes([], cost=0, status=1), "no-path"),
            (line, result_bytes([8, 9, 18], cost=20, expansions=10 ** 9), "expansion budget"),
            (line, result_bytes([8, 9, 18], cost=19), "recomputed cost 20"),
            (line, result_bytes([8, 18], cost=20), "neighbour move"),
            (line, result_bytes([8, 13, 18], cost=20), "neighbour move"),
            (line, result_bytes([0, 9, 18], cost=20), "start state"),
            (line, result_bytes([9, 18], cost=10), "start state"),
            (line, result_bytes([8, 9], cost=10), "goal"),
            (line, result_bytes([8, 9, 9, 18], cost=30), "repeats"),
            (line, result_bytes([8, 9, 27], cost=20), "outside the grid"),
            (problem(change=lambda f: f["blocked"].__setitem__((0, 0, 1), True)),
             result_bytes([8, 9, 18], cost=20), "blocked cell"),
            (problem(change=lambda f: f["allowed"].__setitem__((0, 0, 1), 0)),
             result_bytes([8, 9, 18], cost=20), "not allowed"),
            (problem(height=2, width=2), result_bytes([8, 9, 33], cost=20), "forbidden turn"),
            (problem(height=2, width=2, change=lambda f: f["blocked"].__setitem__((0, 0, 1), True)),
             result_bytes([8, 34], cost=14), "diagonal"),
            (problem(layers=2), result_bytes([8, 35, 36, 45, 26], cost=20), "declared kind"),
            (problem(layers=2, kinds=((0, 1, 5),)), result_bytes([8, 35, 36, 45, 26], cost=30),
             "not allowed in this cell"),
            ({**problem(layers=2, kinds=((0, 1, 5),),
                        change=lambda f: f["via_cells"].fill(1)), "max_vias": 1},
             result_bytes([8, 35, 36, 45, 26], cost=30), "physical vias"),
        )
        for fields, payload, reason in cases:
            def corrupt(command, **kwargs):
                Path(command[2]).write_bytes(payload)
                return 0, b"", b""
            with self.subTest(reason=reason, payload=payload), \
                    patch.object(pcb_route_native, "run_contained", side_effect=corrupt), \
                    self.assertRaisesRegex(BackendError, reason):
                route(RouteProblem(**fields), backend=self.spec, work=self.work)
            self.assertEqual(list(self.work.iterdir()), [])

    def test_kernel_is_selected_only_by_a_validated_route_record(self):
        problem = RouteProblem(**self.straight())
        for value in (object(), {"name": "native"}, {"name": "python"},
                      {**self.spec, "build_record": "provenance.json"},
                      {**self.spec, "build_record_sha256": "ABC"}, {**self.spec, "threads": 4}):
            with self.subTest(backend=repr(value)), self.assertRaises(ContractError) as caught:
                route(problem, backend=value, work=self.work)
            self.assertTrue(caught.exception.path.startswith("/backend"))
        for spec, reason in ((self.copy_build(protocol="kai.route-wire/1")[0], "rebuild"),
                             (self.copy_build(protocol="kai.geodesic-wire/1")[0], "incompatible"),
                             (self.copy_build(limits={**self.metadata["limits"], "max_queue": 1})[0],
                              "incompatible"),
                             ({**self.spec, "build_record_sha256": "0" * 64}, "does not match")):
            with self.subTest(reason=reason), self.assertRaisesRegex(BackendError, reason):
                route(problem, backend=spec, work=self.work)
        spec, binary = self.copy_build()
        self.assertEqual(route(problem, backend=spec, work=self.work).status, "routed")
        with binary.open("ab") as stream:
            stream.write(b"tampered")
        with patch.object(pcb_route_native, "run_contained") as run, \
                self.assertRaisesRegex(BackendError, "hash"):
            route(problem, backend=spec, work=self.work)
        run.assert_not_called()

    def test_invalid_budgets_raise_contract_errors(self):
        problem = RouteProblem(**self.straight())
        limit = self.metadata["limits"]["max_queue"]
        for budgets, where in ((RouteBudgets(max_queue=0), "/budgets/max_queue"),
                               (RouteBudgets(max_queue=limit + 1), "/budgets/max_queue"),
                               (RouteBudgets(max_path=True), "/budgets/max_path"),
                               (RouteBudgets(timeout_s=math.nan), "/budgets/timeout_s")):
            with self.subTest(budgets=budgets), self.assertRaises(ContractError) as caught:
                route(problem, backend=self.spec, work=self.work, budgets=budgets)
            self.assertEqual(caught.exception.path, where)

    def test_wire_routes_the_default_fixture(self):
        rc, error, output = self.raw(wire())
        self.assertEqual(rc, 0, error)
        # cell 0 without direction (state 8), then cell 1 entered moving E (state 9)
        self.assertEqual(output, result_bytes([8, 9], cost=10, expansions=2))

    def test_wire_rejects_malformed_requests_before_solving(self):
        two = {"layers": 2, "costs": ((10, 14),) * 2, "blocked": (0,) * 4, "allowed": (255,) * 4,
               "soft": (0,) * 4, "start": (9, 0, 0, 0), "goal": (0, 1, 0, 0)}
        cases = {
            "bad magic": wire(magic=b"BADMAGIC"),
            "unknown version": wire(version=3),
            "old wire": (wire(magic=b"KAIRTQ1\0", version=1, header=128)[:128] + wire()[144:]),
            "header size": wire(header=120),
            "short header": wire()[:20],
            "truncated": wire()[:-1],
            "trailing": wire() + b"x",
            "zero layers": wire(layers=0),
            "33 layers": wire(layers=33),
            "negative height": wire(height=-1, cells=0, plane=0),
            "oversized product": wire(height=1_000_000, width=1_000_000),
            "inconsistent cells": wire(cells=3),
            "inconsistent plane": wire(plane=3),
            "nine via kinds": wire(kinds=9),
            "bad bend cost": wire(bends=(-2, -1, -1)),
            "zero queue": wire(queue=0),
            "nan deadline": wire(seconds=math.nan),
            "zero step cost": wire(costs=((0, 14),)),
            "via kind order": wire(**two, kinds=1, vias=((1, 0, 5),)),
            "via kind layer": wire(**two, kinds=1, vias=((0, 2, 5),)),
            "duplicate via kind": wire(**two, kinds=2, vias=((0, 1, 5), (0, 1, 6))),
            "blocked value": wire(blocked=(2, 0)),
            "start code": wire(start=(10, 0)),
            "goal value": wire(goal=(0, 2)),
            "soft cost above 1e9": wire(soft=(0, 1_000_000_001)),
            "blocked start": wire(blocked=(1, 0)),
            "no goal": wire(goal=(0, 0)),
            "via bit without a kind": wire(via_cells=(1, 0)),
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                rc, error, output = self.raw(data)
                self.assertEqual(rc, 2, error)
                self.assertIsNone(output)

    def test_wire_bounds_memory_queue_path_and_time_before_allocation(self):
        limits = self.metadata["limits"]
        # Arrays 18, heads 20*8, labels 10*48, heap 10*40, path 10*8 = 1138.
        for data, code in ((wire(queue=limits["max_queue"] + 1), 3), (wire(steps=limits["max_path"] + 1), 3),
                           (wire(memory=1137), 3), (wire(memory=1138), 0), (wire(expansions=1), 3),
                           (wire(steps=1), 3), (wire(seconds=0.), 5)):
            with self.subTest(data=data[88:128]):
                self.assertEqual(self.raw(data)[0], code)


if __name__ == "__main__":
    unittest.main()
