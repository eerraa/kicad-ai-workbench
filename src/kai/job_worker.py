"""Private pinned entrypoint for durable kai supervisors and their contained CLI child."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def main():
    if len(sys.argv) != 6 or sys.argv[1] not in ("--supervise", "--execute"):
        raise SystemExit("private worker requires mode, run/job IDs and pinned workbench/data roots")
    mode, run_id, job_id, workbench, data_root = sys.argv[1:]
    if not Path(workbench).is_absolute() or not Path(data_root).is_absolute():
        raise SystemExit("worker root pins must be absolute paths")
    from kai.platform_support import require_jobs
    try:
        require_jobs()
    except ValueError as exc:
        print(f"kai: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    os.environ["KAI_WORKBENCH"] = workbench
    os.environ["KAI_DATA_ROOT"] = data_root
    from kai import core
    from kai import job_runtime
    core.require_supported_platform()
    if core.WORKBENCH.resolve() != Path(workbench).resolve() or core.DATA_ROOT.resolve() != Path(data_root).resolve():
        raise SystemExit("worker imported a different workbench/data root")
    if core.PORTABLE:
        from kai import portable
        portable.prepare(core.PORTABLE)
    fn = job_runtime.supervise if mode == "--supervise" else job_runtime.execute
    return fn(run_id, job_id)


if __name__ == "__main__":
    raise SystemExit(main())
