"""Cross-package contract of afd: data types, errors, exit codes and shared lookups.

`afd.server`, `afd.capture`, `afd.post` and the CLI exchange only the types defined here.
The entry points each package exports are listed in docs/CONTRACT.md.
"""
from __future__ import annotations

import enum
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Protocol, Tuple

MANIFEST_SCHEMA = 1


class Exit(enum.IntEnum):
    OK = 0
    FAILURE = 1
    USAGE = 2
    NOT_ACTIVE = 3        # stop/status with no capture running
    CAPTURE_FAILED = 4    # the recorder did not start or died
    MISSING_DEP = 5       # ffmpeg, pactl, … not installed or unusable
    NOT_FOUND = 6         # no such sink, stream or input file
    BUSY = 75             # another afd holds the lock


class AfdError(Exception):
    exit_code = Exit.FAILURE


class UsageError(AfdError):
    exit_code = Exit.USAGE


class NotActive(AfdError):
    exit_code = Exit.NOT_ACTIVE


class CaptureFailed(AfdError):
    exit_code = Exit.CAPTURE_FAILED


class MissingDependency(AfdError):
    exit_code = Exit.MISSING_DEP


class TargetNotFound(AfdError):
    exit_code = Exit.NOT_FOUND


class Busy(AfdError):
    exit_code = Exit.BUSY


def runtime_dir() -> Path:
    """Per-user state directory: $AFD_RUNTIME_DIR, else $XDG_RUNTIME_DIR/afd. Created 0700."""
    override = os.environ.get("AFD_RUNTIME_DIR")
    if override:
        path = Path(override)
    else:
        base = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
        path = Path(base) / "afd"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def capture_sink_name() -> str:
    """Name of the capture sink afd creates: $AFD_SINK_NAME, else "afd_sink"."""
    return os.environ.get("AFD_SINK_NAME") or "afd_sink"


def process_start(pid: int, proc_root: Path = Path("/proc")) -> Optional[str]:
    """Start time of a Linux process, None when it is gone or a zombie.

    A pid is reused, a pid together with its start time is not.
    """
    try:
        data = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # The command name, in parentheses, may itself hold spaces and parentheses.
    fields = data[data.rfind(") ") + 2:].split() if ") " in data else []
    if len(fields) < 20 or fields[0] in ("Z", "X", "x"):
        return None
    return fields[19]


def tool(name: str) -> str:
    """Executable for an external tool: $AFD_<NAME> (AFD_FFMPEG, AFD_PW_RECORD, …), else `name`."""
    return os.environ.get("AFD_" + name.upper().replace("-", "_")) or name


# --- audio server ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SampleSpec:
    format: str        # key of afd.formats.SAMPLE_FORMATS
    rate: int
    channels: int


@dataclass(frozen=True)
class Sink:
    index: int
    name: str
    description: str
    spec: SampleSpec
    channels: Tuple[str, ...]          # ffmpeg channel names; () when a position has none
    channel_map: Tuple[str, ...]       # pulse positions as the server reports them
    monitor_source: str
    state: str                         # RUNNING | IDLE | SUSPENDED
    is_default: bool
    properties: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Stream:
    """One playback stream (pulse sink-input)."""
    index: int
    sink_name: str                     # "" while the server has not linked the stream to a sink
    spec: SampleSpec
    channels: Tuple[str, ...]
    channel_map: Tuple[str, ...]
    app_name: str                      # application.name
    app_binary: str                    # application.process.binary
    pid: Optional[int]
    media_name: str                    # media.name
    corked: bool
    muted: bool
    volume_percent: Optional[float]    # loudest channel; None when the server reports none
    properties: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class TapRequest:
    """What to capture.

    monitor  record the monitor of an existing sink; the server is not changed.
    isolate  move the streams matching `selectors` onto a capture sink shaped like them.
    system   make the capture sink the default sink and move every stream onto it.
    exec     create the capture sink only; the caller starts a program that plays into it.

    In system and exec mode the program's shape is not known when the sink is created. With
    `layout=None` the sink is then made wide enough for any program (7.1) with channel mixing
    off where the server allows it, so `Tap.channels` can hold more channels than the program
    uses; `Tap.streams()` reports the real shapes.
    """
    mode: str = "monitor"
    sink: Optional[str] = None         # monitor: sink to tap. Others: where `listen` plays. None = default sink
    selectors: Tuple[str, ...] = ()
    layout: Optional[str] = None       # capture-sink layout (ffmpeg name); None = match the program
    rate: Optional[int] = None         # capture-sink rate; None = match the program
    listen: bool = True                # keep rerouted audio audible on `sink`
    follow: bool = True                # isolate: also take streams that start matching later
    wait_s: float = 0.0                # isolate: wait this long for the first matching stream


@dataclass(frozen=True)
class RestoreReport:
    streams_restored: int = 0
    modules_unloaded: int = 0
    default_sink_restored: bool = False
    warnings: Tuple[str, ...] = ()


class Tap(Protocol):
    """An open capture point. `close()` undoes every server change and is idempotent."""
    mode: str
    source: str                        # pulse source to record
    spec: SampleSpec                   # request exactly this and the server converts nothing
    channels: Tuple[str, ...]          # ffmpeg channel names in `source` order
    sink_name: Optional[str]           # capture sink programs may play into; None in monitor mode
    warnings: Tuple[str, ...]          # what may have degraded the capture, in user terms

    def streams(self) -> Tuple[Stream, ...]:
        """Every stream captured so far, first seen first."""

    def close(self) -> RestoreReport:
        ...


# --- capture --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Toolchain:
    ffmpeg: str
    ffmpeg_version: str
    ffprobe: str
    has_pulse_input: bool
    backends: Tuple[str, ...]          # usable capture backends, preferred first


@dataclass(frozen=True)
class CaptureRequest:
    source: str
    spec: SampleSpec
    channels: Tuple[str, ...]
    master_path: Path                  # lossless master the recorder writes
    backend: str = "auto"              # auto | ffmpeg-pulse | parec | pw-record
    duration_s: Optional[float] = None
    stop_after_silence_s: Optional[float] = None   # stop once audio was heard, then this much silence
    silence_threshold_db: float = -80.0
    log_path: Optional[Path] = None


@dataclass(frozen=True)
class Progress:
    elapsed_s: float
    heard_audio: bool
    silent_for_s: float


@dataclass(frozen=True)
class CaptureResult:
    master_path: Path
    backend: str
    spec: SampleSpec
    channels: Tuple[str, ...]
    started_at: float                  # unix time of the first captured sample
    duration_s: float
    stop_reason: str                   # stop-event | duration | silence | source-gone
    command: Tuple[str, ...]
    warnings: Tuple[str, ...] = ()     # overruns, discontinuities, clipping seen while recording


# --- post-processing ------------------------------------------------------------------------

@dataclass(frozen=True)
class PostOptions:
    trim: bool = True
    threshold_db: float = -80.0        # silence = every channel below this
    min_silence_s: float = 0.2         # shorter dips are program, not silence
    pad_s: float = 0.05                # silence kept before and after the program
    split: bool = False                # one file per program section
    split_gap_s: float = 2.0           # silence that separates two sections
    codec: str = "flac"                # flac | wav | wavpack | alac | opus | aac | eac3 | ac3
    bits: Optional[int] = None         # 16 | 24 | 32; None = the most the codec keeps of the capture
    bitrate: Optional[str] = None      # lossy codecs only
    select: Optional[str] = None       # keep only this layout's channels, unmixed; a subset of the master's
    fold: bool = False                 # drop channels that stayed silent
    downmix: Optional[str] = None      # mix down to this layout
    manifest: bool = True
    tags: Tuple[Tuple[str, str], ...] = ()   # metadata written into the file, as (name, value)


@dataclass(frozen=True)
class ChannelStats:
    name: str                          # ffmpeg channel name
    peak_dbfs: Optional[float]         # None = digital silence
    rms_dbfs: Optional[float]
    active: bool
    energy_share: float                # 0..1 of the total energy


@dataclass(frozen=True)
class Loudness:
    integrated_lufs: Optional[float]
    range_lu: Optional[float]
    true_peak_dbtp: Optional[float]


@dataclass(frozen=True)
class Analysis:
    duration_s: float
    rate: int
    layout: str                        # layout the file declares
    effective_layout: str              # layout of the channels that carry signal
    channels: Tuple[ChannelStats, ...]
    loudness: Loudness
    leading_silence_s: float
    trailing_silence_s: float
    sections: Tuple[Tuple[float, float], ...]   # (start_s, end_s) of each program section
    duplicates: Tuple[Tuple[str, str], ...] = ()  # channel pairs carrying the same signal


@dataclass(frozen=True)
class Output:
    path: Path
    manifest_path: Optional[Path]
    codec: str
    layout: str
    rate: int
    bits: Optional[int]
    start_s: float                     # position of this file inside the master
    end_s: float
    analysis: Analysis
