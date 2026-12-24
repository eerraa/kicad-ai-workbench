"""Observational stage receipts, shared by direct operations and supervised jobs.

Receipts never authorize replay, mutation, adoption, or process termination.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import copy
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import uuid

from . import core, pcb_io

_CURRENT = ContextVar("kai_operation", default=None)


def current():
    return _CURRENT.get()


class Operation:
    def __init__(self, root, name, *, directory=None, storage=None, operation_id=None,
                 deadline_at=None, cancel_check=None, temp_dir=None):
        self.root = Path(root)
        self.run = SimpleNamespace(path=self.root)
        self.identity = operation_id or uuid.uuid4().hex
        self.directory = Path(directory) if directory is not None else (
            Path(storage) if storage is not None else self.root / "scratch" / "operations") / self.identity
        self.path = self.directory / "operation.json"
        self.started = time.monotonic()
        self.deadline = None if deadline_at is None else self.started + max(0, deadline_at - time.time())
        self.cancel_check = cancel_check
        self.temp_dir = Path(temp_dir) if temp_dir is not None else None
        self.value = {"schema": "kai.operation/1", "operation_id": self.identity, "operation": name,
                      "started_at": core.now(), "deadline_at": deadline_at,
                      "stages": [], "terminal": None}
        self.active = None
        self.published = False
        self.outcomes = None

    def is_cancelled(self) -> bool:
        return bool(self.cancel_check and self.cancel_check())

    def reference(self):
        return {"schema": "kai.operation/1", "operation_id": self.identity,
                "path": self.path.relative_to(self.root).as_posix()}

    def relocate(self, directory):
        old_path = self.path
        self.directory = Path(directory)
        self.path = self.directory / "operation.json"
        if self.published:
            self._write()
            pcb_io._safe(self.run, old_path, required=True)
            core.remove_file(old_path)

    def allowance(self, per_stage):
        """Heartbeats/stages never reset the already-declared overall deadline."""
        if self.deadline is None:
            return per_stage
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("operation overall deadline elapsed")
        return remaining if per_stage is None else min(per_stage, remaining)

    def artifact(self, path):
        path = pcb_io._safe(self.run, Path(path), required=True)
        return {"path": path.relative_to(self.root).as_posix(), "sha256": core.sha256_file(path),
                "bytes": path.stat().st_size}

    def publish_artifact(self, path, content):
        path = pcb_io._safe(self.run, Path(path))
        def fill(fd, _temporary):
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        def publish(temporary, target):
            # Atomic create-only publication; never replace an existing caller artifact.
            os.link(temporary, target)
            core.remove_file(temporary)
        core._publish_new(path, fill, replace=publish)
        return self.artifact(path)

    def _write(self):
        pcb_io._safe(self.run, self.directory, folder=True)
        self.directory.mkdir(parents=True, exist_ok=True)
        pcb_io._safe(self.run, self.path)
        def fill(fd, _temporary):
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.value, stream, ensure_ascii=False, allow_nan=False, indent=1)
                stream.flush()
                os.fsync(stream.fileno())
        core._publish_new(self.path, fill)
        self.published = True

    def _progress(self, stage, outcome):
        print(f"kai operation {self.identity} stage {stage['sequence']} "
              f"{stage['name']}: {outcome} (receipt: {self.path})", file=sys.stderr, flush=True)

    def begin(self, name, *, per_stage_timeout_s=None):
        if self.active is not None:
            raise ValueError("previous operation stage has not ended")
        self.allowance(per_stage_timeout_s)
        stage = {"sequence": len(self.value["stages"]) + 1, "name": name,
                 "started_at": core.now(), "elapsed_s": time.monotonic() - self.started,
                 "deadline_at": self.value["deadline_at"], "per_stage_timeout_s": per_stage_timeout_s,
                 "outcome": "running", "artifacts": []}
        self.value["stages"].append(stage)
        self.active = stage
        self._write()
        self._progress(stage, "running")

    def end(self, outcome="completed", **metadata):
        if self.active is None:
            raise ValueError("no active operation stage")
        stage = self.active
        stage.update(copy.deepcopy(metadata), outcome=outcome, finished_at=core.now(),
                     finished_elapsed_s=time.monotonic() - self.started)
        self._write()
        self.active = None
        self._progress(stage, outcome)

    def finish(self, outcome="completed", *, result=None, error=None):
        if self.active is not None:
            self.end("failed" if outcome != "completed" else "completed")
        outcomes = copy.deepcopy(self.outcomes)
        if outcomes is not None and outcome != "completed":
            outcomes["execution"] = outcome
            outcomes["adoption"] = {"status": "not_completed", "eligible_without_approval": False}
        self.value["terminal"] = {"outcome": outcome, "finished_at": core.now(),
                                  "elapsed_s": time.monotonic() - self.started,
                                  "error": error, "outcomes": outcomes, "result": result}
        self._write()


@contextmanager
def operation_scope(root, name, **kwargs):
    active = current()
    if active is not None:
        if Path(root) != active.root and not core.inside_unlinked(Path(root), active.root):
            raise ValueError("nested operation is outside active operation root")
        yield active, False
        return
    operation = Operation(root, name, **kwargs)
    token = _CURRENT.set(operation)
    try:
        yield operation, True
    except BaseException as exc:
        if operation.published:
            operation.finish("failed", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        _CURRENT.reset(token)
