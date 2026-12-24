"""Compare two KiCad XML netlists by connectivity, not by net names.

Thin standalone CLI delegating XML parsing, connectivity diffing and formatting
to `kailib.schematic`.

Usage: python netlist_diff.py OLD.xml NEW.xml [--json OUT]
"""
from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import os as _kai_os, sys as _kai_sys
_KAI_PKG_PARENT = _kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.dirname(_kai_os.path.abspath(__file__))))
if _KAI_PKG_PARENT not in _kai_sys.path:
    _kai_sys.path.insert(0, _KAI_PKG_PARENT)
from kai.core import write_json  # noqa: E402
from kai.schematic import diff_netlists, format_netlist_diff, parse_netlist  # noqa: E402


def main(argv: list[str]) -> int:
    out = diff_netlists(parse_netlist(Path(argv[0])), parse_netlist(Path(argv[1])))
    if "--json" in argv:
        write_json(Path(argv[argv.index("--json") + 1]), out)
    print(format_netlist_diff(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
