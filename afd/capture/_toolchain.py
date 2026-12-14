"""Discovery of the installed recorder tools and of what each of them can capture."""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, Mapping, Optional, Sequence, Tuple

from afd.contracts import MissingDependency, Toolchain, tool
from afd.formats import ff_to_pulse_map, ffmpeg_pulse_is_faithful

try:
    import ctypes
except ImportError:                    # a Python built without libffi
    ctypes = None                      # type: ignore[assignment]

BACKENDS = ("ffmpeg-pulse", "parec", "pw-record")
_PA_CHANNEL_MAP_WAVEEX = 3
_PA_CHANNELS_MAX = 32


@dataclass(frozen=True)
class Inspection:
    toolchain: Toolchain
    ffmpeg_path: str
    producers: Mapping[str, str]       # raw-PCM backend -> executable


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            tuple(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MissingDependency("cannot run %s: %s" % (argv[0], exc)) from exc


def _output(argv: Sequence[str]) -> str:
    result = _run(argv)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()[-5:]
        raise MissingDependency(
            "cannot inspect %s: %s" % (argv[0], "\n".join(detail) or "exit %d" % result.returncode)
        )
    return result.stdout + result.stderr


def _has_pulse_input(formats: str) -> bool:
    # " D  pulse   Pulse audio input" or " DE pulse ..."; the flags column leads the line.
    for line in formats.splitlines():
        fields = line.split()
        if len(fields) >= 2 and "D" in fields[0] and "pulse" in fields[1].split(","):
            return True
    return False


def _pw_record_writes_raw(executable: str) -> bool:
    # Raw output to a pipe needs --raw; older pw-record only writes container files.
    try:
        result = _run((executable, "--help"))
    except MissingDependency:
        return False
    return "--raw" in result.stdout + result.stderr


def inspect() -> Inspection:
    ffmpeg = shutil.which(tool("ffmpeg"))
    if not ffmpeg:
        raise MissingDependency("ffmpeg is not installed or not on PATH")

    version_text = _output((ffmpeg, "-hide_banner", "-version"))
    match = re.search(r"^ffmpeg version\s+(\S+)", version_text, re.MULTILINE)
    version = match.group(1) if match else "unknown"
    has_pulse = _has_pulse_input(_output((ffmpeg, "-hide_banner", "-formats")))

    producers: Dict[str, str] = {}
    parec = shutil.which(tool("parec"))
    if parec:
        producers["parec"] = parec
    pw_record = shutil.which(tool("pw-record"))
    if pw_record and _pw_record_writes_raw(pw_record):
        producers["pw-record"] = pw_record

    backends = tuple(
        name for name in BACKENDS
        if (name == "ffmpeg-pulse" and has_pulse) or name in producers
    )
    return Inspection(
        toolchain=Toolchain(
            ffmpeg=ffmpeg,
            ffmpeg_version=version,
            ffprobe=shutil.which(tool("ffprobe")) or tool("ffprobe"),
            has_pulse_input=has_pulse,
            backends=backends,
        ),
        ffmpeg_path=ffmpeg,
        producers=producers,
    )


@lru_cache(maxsize=None)
def _libpulse():
    """(libpulse, its pa_channel_map structure), or None when it cannot be loaded."""
    if ctypes is None:
        return None

    class ChannelMap(ctypes.Structure):
        _fields_ = [("channels", ctypes.c_uint8), ("map", ctypes.c_int * _PA_CHANNELS_MAX)]

    try:
        library = ctypes.CDLL("libpulse.so.0")
        library.pa_channel_map_init_extend.restype = ctypes.c_void_p
        library.pa_channel_map_init_extend.argtypes = (
            ctypes.POINTER(ChannelMap), ctypes.c_uint, ctypes.c_int,
        )
        library.pa_channel_position_to_string.restype = ctypes.c_char_p
        library.pa_channel_position_to_string.argtypes = (ctypes.c_int,)
    except (OSError, AttributeError):
        return None
    return library, ChannelMap


def pulse_default_map(count: int) -> Optional[Tuple[str, ...]]:
    """The channel map the installed libpulse gives an unnamed `count`-channel stream.

    This is what FFmpeg's pulse input asks the server for. The answer differs between libpulse
    releases (eight channels end in side-left/side-right in 17 and in the two front-of-center
    positions in older ones), so it is asked rather than assumed. None when libpulse cannot
    be loaded.
    """
    loaded = _libpulse()
    if loaded is None or not 0 < count <= _PA_CHANNELS_MAX:
        return None
    library, channel_map_type = loaded
    channel_map = channel_map_type()
    if not library.pa_channel_map_init_extend(
        ctypes.byref(channel_map), count, _PA_CHANNEL_MAP_WAVEEX
    ):
        return None
    names = []
    for index in range(channel_map.channels):
        name = library.pa_channel_position_to_string(channel_map.map[index])
        if name is None:
            return None
        names.append(name.decode("ascii"))
    return tuple(names)


def pulse_input_is_faithful(channels: Sequence[str]) -> bool:
    """Whether FFmpeg's pulse input receives exactly `channels`, in this order, unmixed."""
    default = pulse_default_map(len(channels))
    if default is None:
        return ffmpeg_pulse_is_faithful(channels)
    return default == ff_to_pulse_map(channels)
