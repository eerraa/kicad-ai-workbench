"""Narrow KiCad board-operations backend boundary.

Pure-stdlib package so both `.venv` orchestrators and KiCad's bundled Python SWIG
scripts can import their respective submodules without third-party dependencies.
"""
from __future__ import annotations

from .protocol import BackendResult, KiCadBackend
from .swig_subprocess import SwigSubprocessBackend, get_backend, set_backend

__all__ = [
    "BackendResult",
    "KiCadBackend",
    "SwigSubprocessBackend",
    "get_backend",
    "set_backend",
]
