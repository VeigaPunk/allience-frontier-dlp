"""Where the tests keep their temporary files.

`AFD_TEST_SCRATCH` names the base directory; without it the system temporary directory is
used (which honours `TMPDIR`).
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def scratch_root(name: str) -> Path:
    """An existing private directory `name` for one test module's temporary files."""
    base = os.environ.get("AFD_TEST_SCRATCH")
    if base:
        root = Path(base)
    else:
        root = Path(tempfile.gettempdir()) / ("afd-tests-%d" % os.getuid())
    path = root / name
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path
