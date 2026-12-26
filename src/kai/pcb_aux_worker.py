"""One-shot, supervised helper. No tool registry, server, arbitrary command or output path."""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import sys
import time
from importlib import metadata
from pathlib import Path


VERSION = "0.27.0"
MEMORY_BYTES = 2 * 1024**3
MAX_RESULT_BYTES = 16 * 1024**2


def _limit_memory():
    if sys.platform == "linux":
        import resource
        # Limit address space before importing third-party code. Preserve tighter host limits.
        limits = resource.getrlimit(resource.RLIMIT_AS)
        cap = min([MEMORY_BYTES, *(n for n in limits if n != resource.RLIM_INFINITY)])
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        return
    # The outer supervisor continues to own the process tree and deadline. This nested
    # job adds only a per-process commit limit, before importing any optional packages.
    from kai.job_process import _ExtendedLimits, _api, _check
    api = _api()
    job = _check(api.CreateJobObjectW(None, None))
    try:
        limits = _ExtendedLimits()
        limits.basic.flags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
        limits.process_memory = MEMORY_BYTES
        _check(api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        _check(api.AssignProcessToJobObject(job, api.GetCurrentProcess()))
    finally:
        api.CloseHandle(job)  # kernel retains the job while this process is a member


def _local_only(event, args):
    # Guard ordinary Python APIs. This is not a network sandbox for native code.
    if event.startswith("socket.") or event in ("subprocess.Popen", "os.system", "os.startfile"):
        raise PermissionError(f"{event} is disabled in PCB analysis")


def _compute(name: str, board: str, options: dict) -> dict:
    # Use only the local functions shipped in the base distribution.
    # Never resolve a function by name from the registry (it includes writes and I/O).
    if name == "placement_analyze":
        from kicad_tools.mcp.tools.placement import placement_analyze
        return placement_analyze(board, **options).to_dict()
    if name == "evaluate_placement":
        from kicad_tools.mcp.tools.optimize_placement import evaluate_placement
        return evaluate_placement(board, **options)
    if name == "placement_suggestions":
        from kicad_tools.mcp.tools.placement import placement_suggestions
        return placement_suggestions(board, **options)
    if name == "list_mistake_categories":
        from kicad_tools.mcp.tools.mistakes import list_mistake_categories
        return list_mistake_categories()
    if name == "detect_mistakes":
        from kicad_tools.mcp.tools.mistakes import detect_mistakes
        return detect_mistakes(board, **options)
    if name == "measure_clearance":
        from kicad_tools.mcp.tools.analysis import measure_clearance
        return measure_clearance(board, **options).to_dict()
    if name == "board_summary":
        from kicad_tools.mcp.tools.analysis import analyze_board
        return analyze_board(board).to_dict()
    if name == "board_inspect":
        from kicad_tools.mcp.tools.analysis import board_inspect
        return board_inspect(board, **options)
    if name == "get_unrouted_nets":
        from kicad_tools.mcp.tools.routing import get_unrouted_nets
        return get_unrouted_nets(board, **options).to_dict()
    raise ValueError("unsupported analysis")


def _experiment(board, options):
    from kicad_tools.mcp.tools.routing import route_net_auto
    # The output location is fixed and the directory must be new. In particular
    # no caller can request overwriting the input or writing partial copper.
    output = Path.cwd() / "trial" / "board.kicad_pcb"
    output.parent.mkdir()
    return route_net_auto(board, options["net_name"], output_path=str(output),
                          strategy=options["strategy"], enable_repair=options["enable_repair"],
                          enable_via_resolution=options["enable_via_resolution"],
                          diagnose_unrouted_budget=options["diagnose_unrouted_budget"])


def main():
    from kai.diagnostic_calls import exception_kind
    _limit_memory()
    sys.addaudithook(_local_only)
    try:
        version = metadata.version("kicad-tools")
    except metadata.PackageNotFoundError:
        version = None
    if version != VERSION:
        sys.exit(f"Need kicad-tools=={VERSION} (found {version or 'none'}). Use setup.ps1 -WithAnalysis.")
    board = str(Path("input/board.kicad_pcb").absolute())
    for name, options in json.loads(sys.argv[1]).items():
        start, clock = time.time(), time.perf_counter()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                if sys.argv[2:] == ["--experiment"] and name == "route_net_auto":
                    result = _experiment(board, options)
                else:
                    result = _compute(name, board, options)
            record = json.dumps({"tool": name, "result": result, "timing": [start, time.perf_counter() - clock]},
                                allow_nan=False)
            if len(record) > MAX_RESULT_BYTES:
                raise ValueError("analysis result exceeds the size limit")
        except Exception as exc:
            record = json.dumps({"tool": name, "error": f"{type(exc).__name__}: {exc}"[:1024],
                                 "error_kind": exception_kind(exc),
                                 "timing": [start, time.perf_counter() - clock]})
        print(record, flush=True)


if __name__ == "__main__":
    # -I omits the script directory and user paths. Load this checkout's supervisor.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
