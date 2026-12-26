"""Platform capabilities checked before opening a run or preparing mutable state."""
from __future__ import annotations

import os
import re


# Supported headless baseline for doctor. Other portable tools keep their own dependency checks.
LINUX_COMMANDS = ("doctor", "job schema", "job validate", "start", "status", "verify-source",
                  "erc", "netlist", "drc", "list", "integrate status")
JOBS_REQUIRE_WINDOWS = "durable kai execution requires Windows Job Object containment on this host"
PUBLICATION_REQUIRES_WINDOWS = "source-apply (including --dry-run) requires Windows handle-pinned publication"


def require_jobs() -> None:
    if os.name != "nt":
        raise ValueError(JOBS_REQUIRE_WINDOWS)


def require_command(a) -> None:
    from . import core
    core.require_supported_platform()
    if os.name == "nt":
        return
    if a.cmd == "job" and a.job_cmd not in ("schema", "validate"):
        core.die(JOBS_REQUIRE_WINDOWS)
    if a.cmd == "source-apply":
        core.die(PUBLICATION_REQUIRES_WINDOWS)
    if a.cmd == "integrate" and getattr(a, "target", None) == "path":
        core.die("integrate path requires Windows HKCU user PATH management")
    if a.cmd == "route" and a.engine == "grid":
        hint = ". --no-fanout belongs to --engine freerouting" if a.no_fanout else ""
        core.die(f"the native grid router requires Windows MSVC x64{hint}")
    if a.cmd == "pcb" and a.pcb_cmd == "geodesic" and a.backend == "native":
        core.die("native geodesic kernels require Windows MSVC x64")


def kicad_10_0(version: str | None) -> bool:
    """KiCad 10.0 patch release, optionally with a distribution build suffix."""
    return bool(version and re.fullmatch(r"10\.0\.[0-9]+(?:[-+][\w.+~-]+)?", version.strip()))


def require_check_cli() -> None:
    """Reject incompatible tools before a check can replace evidence from an earlier invocation."""
    from . import core
    if os.name == "nt":
        return
    try:
        rc, out, err, _ = core.run_cmd([core.KICAD_CLI, "version"], timeout=60)
    except OSError as exc:
        problem = str(exc)
    else:
        if rc == 0 and kicad_10_0(out):
            return
        problem = f"version probe exited {rc}: {(err or out).strip()[:300]}" if rc else repr(out.strip()[:300])
    core.die(f"Linux checks require kicad-cli 10.0.x ({core.KICAD_CLI}): {problem}. Check KAI_KICAD_BIN.")
