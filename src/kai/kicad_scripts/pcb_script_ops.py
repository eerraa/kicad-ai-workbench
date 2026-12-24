"""Run a supervised pcbnew script against a temporary board copy (`kai pcb script`).

Invoked under KiCad 10's bundled Python via `SwigSubprocessBackend.run_script`:
    <KiCad python> pcb_script_ops.py --board IN.kicad_pcb --script SCRIPT.py --out OUT.kicad_pcb
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import traceback
import types

import os as _kai_os, sys as _kai_sys
_KAI_PKG_PARENT = _kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.abspath(__file__))))
if _KAI_PKG_PARENT not in _kai_sys.path:
    _kai_sys.path.insert(0, _KAI_PKG_PARENT)
from kai.kicad_backend import swig_runtime

swig_runtime.configure_headless()

import pcbnew  # noqa: E402


def _load_edit(path: str):
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("_kai_pcb_script", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load script: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    fn = getattr(mod, "edit", None)
    if not callable(fn):
        raise TypeError("script must define callable edit(board, pcbnew, kai)")
    return fn


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--board", "--script", "--out"):
        ap.add_argument(name, required=True)
    args = ap.parse_args(argv)
    try:
        edit_fn = _load_edit(args.script)
        board = swig_runtime.load_board(pcbnew, args.board)
        kai = types.SimpleNamespace(via_width=swig_runtime.via_width,
                                    delete_item=swig_runtime.delete_item,
                                    item_uuid=swig_runtime.item_uuid)
        ret = edit_fn(board, pcbnew, kai)
        if not swig_runtime.save_board(pcbnew, args.out, board, skip_settings=True):
            raise RuntimeError(f"KiCad SaveBoard returned False: {args.out}")
        payload = {"ok": True, "kicad_version": pcbnew.Version()}
        if ret is not None:
            try:
                json.dumps(ret, allow_nan=False)
            except (TypeError, ValueError):
                pass
            else:
                payload["result"] = ret
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 1
    swig_runtime.emit(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
