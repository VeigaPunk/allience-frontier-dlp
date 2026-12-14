"""Lossless capture of a PulseAudio or PipeWire source into a CAF master."""
from __future__ import annotations

from afd.contracts import Toolchain

from ._recorder import record
from ._toolchain import inspect


def probe() -> Toolchain:
    """Return the installed FFmpeg and capture backends, in preference order."""
    return inspect().toolchain


__all__ = ["probe", "record"]
