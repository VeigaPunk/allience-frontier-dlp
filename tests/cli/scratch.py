"""Where the tests keep their temporary files.

`AFD_TEST_SCRATCH` names the directory. Without it the system temporary directory is used,
except on the development host, whose scratch volume is preferred when it is present.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_DEVELOPMENT_SCRATCH = Path("/fast/scratch/afdlp/cli")


def scratch_root(name: str) -> Path:
    """An existing directory `name` for one test module's temporary files."""
    override = os.environ.get("AFD_TEST_SCRATCH")
    if override:
        bases = [Path(override)]
    else:
        bases = [Path(tempfile.gettempdir()) / ("afd-tests-%d" % os.getuid())]
        if _DEVELOPMENT_SCRATCH.parent.is_dir():
            bases.insert(0, _DEVELOPMENT_SCRATCH)
    error = None
    for base in bases:
        path = base / name
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            error = exc
            continue
        return path
    raise RuntimeError("no writable scratch directory for the tests: %s" % error)
