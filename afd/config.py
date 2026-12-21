"""Plain-data configuration loading for the command line interface."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Dict, Mapping, Optional


# Only command defaults belong here. Runtime/tool discovery variables are read by
# contracts.py at the point of use and are intentionally not config-file keys.
CONFIG_KEYS = frozenset({
    "AFD_SINK",
    "AFD_APP",
    "AFD_SYSTEM",
    "AFD_LAYOUT",
    "AFD_RATE",
    "AFD_NO_LISTEN",
    "AFD_LISTEN_SINK",
    "AFD_NO_FOLLOW",
    "AFD_WAIT",
    "AFD_BACKEND",
    "AFD_DURATION",
    "AFD_STOP_AFTER_SILENCE",
    "AFD_NO_TRIM",
    "AFD_THRESHOLD",
    "AFD_MIN_SILENCE",
    "AFD_PAD",
    "AFD_SPLIT",
    "AFD_GAP",
    "AFD_CODEC",
    "AFD_BITS",
    "AFD_BITRATE",
    "AFD_SELECT",
    "AFD_FOLD",
    "AFD_DOWNMIX",
    "AFD_NO_MANIFEST",
    "AFD_TAG",
    "AFD_OUTPUT",
    "AFD_KEEP_MASTER",
    "AFD_NOTIFY",
})


def config_path(environ: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if environ is None else environ
    explicit = env.get("AFD_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    base = env.get("XDG_CONFIG_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".config") / "afd" / "config"


def _value(text: str) -> str:
    value = text.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    if value.startswith("~/"):
        value = os.path.expanduser(value)
    return value


def load_config(
    environ: Optional[Mapping[str, str]] = None,
    warn: Optional[Callable[[str], None]] = None,
) -> Dict[str, str]:
    """Return config-file values overlaid with AFD_* command-default variables.

    Lines are parsed strictly as KEY=VALUE data. No shell syntax is evaluated.
    Unknown file keys and malformed lines produce a warning and no value.
    """
    env = os.environ if environ is None else environ
    emit = warn if warn is not None else lambda message: None
    values: Dict[str, str] = {}
    path = config_path(env)
    try:
        with path.open("r", encoding="utf-8") as stream:
            for number, raw in enumerate(stream, 1):
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].lstrip()
                key, separator, raw_value = line.partition("=")
                key = key.strip()
                if not separator or not key.isidentifier() or not key.isupper():
                    emit("%s:%d: malformed config line" % (path, number))
                    continue
                if key not in CONFIG_KEYS:
                    emit("%s:%d: unknown key %s" % (path, number, key))
                    continue
                values[key] = _value(raw_value)
    except FileNotFoundError:
        pass
    except OSError as exc:
        emit("cannot read config %s: %s" % (path, exc))
    for key in CONFIG_KEYS:
        if key in env:
            values[key] = env[key]
    return values


def as_bool(value: str, key: str) -> bool:
    from .contracts import UsageError

    normalized = value.strip().lower()
    if normalized in ("1", "y", "yes", "true", "on"):
        return True
    if normalized in ("0", "n", "no", "false", "off"):
        return False
    raise UsageError("%s expects a boolean, got %r" % (key, value))
