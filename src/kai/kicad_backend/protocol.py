"""Protocol for KiCad board operations, decoupling kai from KiCad 10 SWIG.

Keeping this surface narrow and file/JSON-bound allows swapping the current
KiCad 10 `pcbnew` SWIG subprocess backend for a future KiCad 11 headless IPC
backend (`kicad-cli api-server`) under the exact same fixture test suite.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable


@dataclass(frozen=True)
class BackendResult:
    returncode: int
    stdout: str
    stderr: str
    elapsed: float
    payload: dict[str, Any] | None = None


@runtime_checkable
class KiCadBackend(Protocol):
    name: str

    def provenance_tag(self) -> str: ...

    def version(self, *, timeout: float = 120, runner: Callable | None = None) -> BackendResult: ...

    def facts(self, board: Path, out: Path, *, timeout: float = 600,
              runner: Callable | None = None) -> BackendResult: ...

    def sync_meta(self, board: Path, out: Path, *, cwd: Path | None = None,
                  env: dict[str, str] | None = None, timeout: float = 600,
                  log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def check_footprint_aliases(self, board: Path, spec: Path, out: Path, *, cwd: Path | None = None,
                                env: dict[str, str] | None = None, timeout: float = 600,
                                log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def template_pads(self, board: Path, spec: Path, out: Path, *, timeout: float = 600,
                      log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def extract_geometry(self, board: Path, request: Path, out: Path, *, cwd: Path | None = None,
                         env: dict[str, str] | None = None, timeout: float = 600,
                         log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def extract_paste(self, board: Path, out: Path, *, cwd: Path | None = None, env: dict[str, str] | None = None,
                      timeout: float = 600, runner: Callable | None = None) -> BackendResult: ...

    def apply_delta(self, board: Path, source: Path, request: Path, out: Path, geometry: Path,
                    result: Path, *, meta_out: Path | None = None, cwd: Path | None = None,
                    env: dict[str, str] | None = None, timeout: float = 600,
                    log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def eval_rules(self, board: Path, request: Path, out: Path, *, cwd: Path | None = None,
                   env: dict[str, str] | None = None, timeout: float = 600,
                   log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def prepare_dsn(self, board: Path, out_board: Path, dsn: Path, locks: Path, *,
                    ripup_nets: str = "", lock_others: bool = False, timeout: float = 600,
                    log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def import_ses(self, board: Path, ses: Path, out: Path, *, locks: Path | None = None,
                   strip_new_copper_nets_file: Path | None = None, timeout: float = 600,
                   log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def place(self, board: Path, spec: Path, out: Path, *, timeout: float = 600,
              log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def set_clearances(self, board: Path, spec: Path, out: Path, *, timeout: float = 600,
                       log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def strip(self, board: Path, out: Path, *, timeout: float = 600,
              log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def remove_items(self, board: Path, out: Path, uuids: Path, protect: Path, *,
                     timeout: float = 600, log: Path | None = None,
                     runner: Callable | None = None) -> BackendResult: ...

    def fillet(self, board: Path, out: Path, radius: float, min_radius: float, *,
               skip_nets: Path | None = None, keep_sharp: Path | None = None,
               angle: int | float | None = None, timeout: float = 600,
               log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...

    def run_script(self, board: Path, script: Path, out: Path, *, cwd: Path | None = None,
                   env: dict[str, str] | None = None, timeout: float = 600,
                   log: Path | None = None, runner: Callable | None = None) -> BackendResult: ...
