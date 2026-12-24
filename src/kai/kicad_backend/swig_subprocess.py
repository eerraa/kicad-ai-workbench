"""KiCad 10 SWIG subprocess implementation of the narrow `KiCadBackend` protocol."""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from .. import core
from .protocol import BackendResult, KiCadBackend


class SwigSubprocessBackend:
    """Invoke KiCad 10's bundled Python scripts under the unified supervised runner."""

    name = "kicad10-swig-subprocess"

    def provenance_tag(self) -> str:
        runtime_path = Path(__file__).with_name("swig_runtime.py")
        return f"kicad_backend={self.name}; swig_runtime sha256={core.sha256_file(runtime_path)}"

    def _run(self, cmd: list, *, cwd: Path | None = None, env: dict[str, str] | None = None,
             timeout: float = 600, log: Path | None = None,
             runner: Callable | None = None) -> BackendResult:
        import os
        run_fn = core.run_cmd if runner is None else runner
        pkg_parent = str(core.PACKAGE_ROOT.parent)
        merged_env = dict(env or {})
        existing_pp = merged_env.get("PYTHONPATH") or os.environ.get("PYTHONPATH", "")
        merged_env["PYTHONPATH"] = os.pathsep.join([p for p in (pkg_parent, existing_pp) if p])
        kwargs: dict = {"timeout": timeout, "env": merged_env}
        if cwd is not None:
            kwargs["cwd"] = cwd
        if log is not None:
            kwargs["log"] = log
        rc, out, err, elapsed = run_fn(cmd, **kwargs)
        return BackendResult(rc, out, err, elapsed, core.last_json(out))

    def version(self, *, timeout: float = 120, runner: Callable | None = None) -> BackendResult:
        return self._run(
            [core.KICAD_PY, "-c",
             "from kai.kicad_backend import swig_runtime; swig_runtime.configure_headless(); "
             "import pcbnew; print(pcbnew.Version())"],
            cwd=core.PACKAGE_ROOT.parent, timeout=timeout, runner=runner,
        )

    def facts(self, board: Path, out: Path, *, timeout: float = 600,
              runner: Callable | None = None) -> BackendResult:
        return self._run([core.KICAD_PY, core.OPS, "facts", "--board", board, "--out", out],
                         timeout=timeout, runner=runner)

    def sync_meta(self, board: Path, out: Path, *, cwd: Path | None = None,
                  env: dict[str, str] | None = None, timeout: float = 600,
                  log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        return self._run([core.KICAD_PY, core.OPS, "sync-meta", "--board", board, "--out", out],
                         cwd=cwd, env=env, timeout=timeout, log=log, runner=runner)

    def check_footprint_aliases(self, board: Path, spec: Path, out: Path, *, cwd: Path | None = None,
                                env: dict[str, str] | None = None, timeout: float = 600,
                                log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        return self._run(
            [core.KICAD_PY, core.OPS, "check-fp-aliases", "--board", board, "--spec", spec, "--out", out],
            cwd=cwd, env=env, timeout=timeout, log=log, runner=runner,
        )

    def template_pads(self, board: Path, spec: Path, out: Path, *, timeout: float = 600,
                      log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        return self._run(
            [core.KICAD_PY, core.OPS, "template-pads", "--board", board, "--spec", spec, "--out", out],
            timeout=timeout, log=log, runner=runner,
        )

    def extract_geometry(self, board: Path, request: Path, out: Path, *, cwd: Path | None = None,
                         env: dict[str, str] | None = None, timeout: float = 600,
                         log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        return self._run(
            [core.KICAD_PY, core.OPS, "geometry", "--board", board, "--request", request, "--out", out],
            cwd=cwd, env=env, timeout=timeout, log=log, runner=runner,
        )

    def extract_paste(self, board: Path, out: Path, *, cwd: Path | None = None, env: dict[str, str] | None = None,
                      timeout: float = 600, runner: Callable | None = None) -> BackendResult:
        return self._run([core.KICAD_PY, core.OPS.with_name("pcb_paste_ops.py"), "--board", board, "--out", out],
                         cwd=cwd, env=env, timeout=timeout, runner=runner)

    def apply_delta(self, board: Path, source: Path, request: Path, out: Path, geometry: Path,
                    result: Path, *, meta_out: Path | None = None, cwd: Path | None = None,
                    env: dict[str, str] | None = None, timeout: float = 600,
                    log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        delta_ops = core.OPS.with_name("pcb_delta_ops.py")
        cmd = [core.KICAD_PY, delta_ops, "--board", board, "--source", source, "--request", request,
               "--out", out, "--geometry", geometry, "--result", result]
        if meta_out is not None:
            cmd += ["--meta-out", meta_out]
        return self._run(cmd, cwd=cwd, env=env, timeout=timeout, log=log, runner=runner)

    def eval_rules(self, board: Path, request: Path, out: Path, *, cwd: Path | None = None,
                   env: dict[str, str] | None = None, timeout: float = 600,
                   log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        rule_ops = core.OPS.with_name("pcb_rule_ops.py")
        return self._run(
            [core.KICAD_PY, rule_ops, "--board", board, "--request", request, "--out", out],
            cwd=cwd, env=env, timeout=timeout, log=log, runner=runner,
        )

    def prepare_dsn(self, board: Path, out_board: Path, dsn: Path, locks: Path, *,
                    ripup_nets: str = "", lock_others: bool = False, timeout: float = 600,
                    log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        cmd = [core.KICAD_PY, core.OPS, "prepare", "--board", board, "--out-board", out_board,
               "--dsn", dsn, "--locks", locks, "--ripup-nets", ripup_nets]
        if lock_others:
            cmd.append("--lock-others")
        return self._run(cmd, timeout=timeout, log=log, runner=runner)

    def import_ses(self, board: Path, ses: Path, out: Path, *, locks: Path | None = None,
                   strip_new_copper_nets_file: Path | None = None, timeout: float = 600,
                   log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        cmd = [core.KICAD_PY, core.OPS, "import-ses", "--board", board, "--ses", ses, "--out", out]
        if locks is not None:
            cmd += ["--locks", locks]
        if strip_new_copper_nets_file is not None:
            cmd += ["--strip-new-copper-nets-file", strip_new_copper_nets_file]
        return self._run(cmd, timeout=timeout, log=log, runner=runner)

    def place(self, board: Path, spec: Path, out: Path, *, timeout: float = 600,
              log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        return self._run(
            [core.KICAD_PY, core.OPS, "place", "--board", board, "--spec", spec, "--out", out],
            timeout=timeout, log=log, runner=runner,
        )

    def set_clearances(self, board: Path, spec: Path, out: Path, *, timeout: float = 600,
                       log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        return self._run(
            [core.KICAD_PY, core.OPS, "set-clearances", "--board", board, "--spec", spec, "--out", out],
            timeout=timeout, log=log, runner=runner,
        )

    def strip(self, board: Path, out: Path, *, timeout: float = 600,
              log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        return self._run(
            [core.KICAD_PY, core.OPS, "strip", "--board", board, "--out", out],
            timeout=timeout, log=log, runner=runner,
        )

    def remove_items(self, board: Path, out: Path, uuids: Path, protect: Path, *,
                     timeout: float = 600, log: Path | None = None,
                     runner: Callable | None = None) -> BackendResult:
        return self._run(
            [core.KICAD_PY, core.OPS, "remove-items", "--board", board, "--out", out,
             "--uuids", uuids, "--protect", protect],
            timeout=timeout, log=log, runner=runner,
        )

    def fillet(self, board: Path, out: Path, radius: float, min_radius: float, *,
               skip_nets: Path | None = None, keep_sharp: Path | None = None,
               angle: int | float | None = None, timeout: float = 600,
               log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        fillet_ops = core.FILLET_OPS
        cmd = [core.KICAD_PY, fillet_ops, "--board", board, "--out", out,
               "--radius", f"{radius:g}", "--min-radius", f"{min_radius:g}"]
        if skip_nets is not None:
            cmd += ["--skip-nets", skip_nets]
        if keep_sharp is not None:
            cmd += ["--keep-sharp", keep_sharp]
        if angle:
            cmd += ["--angle", str(angle)]
        return self._run(cmd, timeout=timeout, log=log, runner=runner)

    def run_script(self, board: Path, script: Path, out: Path, *, cwd: Path | None = None,
                   env: dict[str, str] | None = None, timeout: float = core.DEFAULT_CMD_TIMEOUT_S,
                   log: Path | None = None, runner: Callable | None = None) -> BackendResult:
        script_ops = core.OPS.with_name("pcb_script_ops.py")
        return self._run(
            [core.KICAD_PY, script_ops, "--board", board, "--script", script, "--out", out],
            cwd=cwd, env=env, timeout=timeout, log=log, runner=runner,
        )


_DEFAULT_BACKEND: KiCadBackend = SwigSubprocessBackend()
_ACTIVE_BACKEND: KiCadBackend = _DEFAULT_BACKEND


def get_backend() -> KiCadBackend:
    """Return the active narrow KiCad backend adapter."""
    return _ACTIVE_BACKEND


def set_backend(backend: KiCadBackend | None) -> KiCadBackend:
    """Override the active KiCad backend (None restores the default SWIG subprocess backend)."""
    global _ACTIVE_BACKEND
    if backend is None:
        _ACTIVE_BACKEND = _DEFAULT_BACKEND
    else:
        if not isinstance(backend, KiCadBackend):
            raise TypeError(f"expected a KiCadBackend implementation, got {type(backend).__name__}")
        _ACTIVE_BACKEND = backend
    return _ACTIVE_BACKEND
