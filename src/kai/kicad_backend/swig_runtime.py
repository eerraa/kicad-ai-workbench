"""KiCad 10 SWIG runtime guards shared by all scripts invoked under KiCad's bundled Python.

Pure stdlib (optional `wx` import) so both KiCad's embedded Python and `.venv` unit tests
with mocked `pcbnew` can import this module without third-party dependencies.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any


_HEADLESS_STATE: dict[str, Any] | None = None


def configure_headless() -> dict[str, Any]:
    """Suppress wxWidgets assert/log modal dialogs that hang headless KiCad 10 Python runs."""
    global _HEADLESS_STATE
    os.environ.setdefault("WXSUPPRESS_SIZER_FLAGS_CHECK", "1")
    if _HEADLESS_STATE is not None:
        return dict(_HEADLESS_STATE)
    state: dict[str, Any] = {"wx_available": False, "asserts_disabled": False, "logging_disabled": False}
    try:
        import wx  # type: ignore[import-not-found]
    except ImportError:
        _HEADLESS_STATE = state
        return dict(state)
    state["wx_available"] = True
    disable_asserts = getattr(wx, "DisableAsserts", None)
    if callable(disable_asserts):
        disable_asserts()
        state["asserts_disabled"] = True
    log_cls = getattr(wx, "Log", None)
    enable_logging = getattr(log_cls, "EnableLogging", None) if log_cls is not None else None
    if callable(enable_logging):
        enable_logging(False)
        state["logging_disabled"] = True
    _HEADLESS_STATE = state
    return dict(state)


def load_board(pcbnew_mod: Any, path: Any) -> Any:
    """Load a KiCad board after ensuring headless dialog suppression is active."""
    configure_headless()
    board = pcbnew_mod.LoadBoard(str(path))
    if board is None:
        raise RuntimeError(f"KiCad could not load board: {path}")
    return board


def save_board(pcbnew_mod: Any, path: Any, board: Any, *, skip_settings: bool = True) -> bool:
    """Save a KiCad board, skipping `.kicad_pro` sidecar rewrites by default."""
    return bool(pcbnew_mod.SaveBoard(str(path), board, bool(skip_settings)))


def delete_item(board: Any, item: Any) -> None:
    """Delete a board item safely via `board.Delete()` instead of leaky `board.Remove()`.

    In KiCad 10 SWIG, `board.Remove()` sets `thisown = 1` on the wrapper, causing C++ memory
    leaks, stdout SWIG noise, and untyped `SwigPyObject` returns on subsequent board calls.
    """
    if hasattr(board, "Delete"):
        board.Delete(item)
    else:
        board.Remove(item)


def via_width(via: Any, layer: Any = None, *, pcbnew_mod: Any = None) -> int | None:
    """Return a via's width/diameter in nm using an explicit copper layer argument.

    In KiCad 10 SWIG, zero-argument `PCB_VIA.GetWidth()` triggers a wxWidgets assertion
    dialog that hangs headless execution indefinitely. Always pass `via.TopLayer()` or an
    explicit copper layer ID.
    """
    if not hasattr(via, "GetWidth"):
        return None
    if layer is None:
        if hasattr(via, "TopLayer"):
            layer = via.TopLayer()
        elif pcbnew_mod is not None and hasattr(pcbnew_mod, "F_Cu"):
            layer = pcbnew_mod.F_Cu
        else:
            raise ValueError("via_width requires an explicit copper layer or via.TopLayer()")
    return via.GetWidth(layer)


def via_drill(via: Any) -> int | None:
    """Return a via's drill diameter in nm when exposed by the SWIG wrapper."""
    return via.GetDrillValue() if hasattr(via, "GetDrillValue") else None


def item_uuid(item: Any) -> str:
    """Stable KIID string identity across board save/load."""
    return item.m_Uuid.AsString()


def emit(result: dict[str, Any]) -> None:
    """Write one flushed JSON line isolated from SWIG's block-buffered stdout noise."""
    sys.stdout.write("\n" + json.dumps(result) + "\n")
    sys.stdout.flush()
