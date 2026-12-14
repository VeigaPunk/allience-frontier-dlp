"""Streaming probe and analysis of one audio stream.

`probe` reads container metadata with ffprobe. `scan` decodes the selected
sample range exactly once as interleaved little-endian float64: every chunk is
folded into per-channel and per-channel-pair sums, so memory stays bounded no
matter how long the file is. Loudness is measured by ffmpeg's EBU R128 filter
on the same sample range instead of loading the audio.

The public result keeps both unpadded sample positions (`trim_start`,
`trim_end`, `sections`) and the `Analysis` contract whose times are relative to
the selected range.
"""
from __future__ import annotations

import array
import json
import math
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from ..contracts import (
    Analysis,
    CaptureFailed,
    ChannelStats,
    Loudness,
    MissingDependency,
    UsageError,
    tool,
)
from ..formats import FFMPEG_DEFAULT_LAYOUT, layout_channels, layout_name

# Floating point slack for "this run is at least this many samples" comparisons.
# Durations such as 0.2 s do not convert exactly through binary floating point
# (0.2 * 8000 == 1600.0000000000002), while a run of exactly the requested
# number of samples must count. One nano-sample is far below real precision.
_SAMPLE_EPS = 1e-9

# Captured stderr is diagnostic only; keep a bounded tail per child.
_STDERR_LIMIT = 64 * 1024
_STDOUT_CHUNK = 1 << 20
_PROBE_OUTPUT_LIMIT = 8 << 20

# Two nonsilent channels are duplicates when the residual after the optimal
# positive gain is at most this fraction of the duplicated channel's energy.
# Integer PCM additionally gets one decoded quantum of allowance, so a gain
# copy that rounded to 16 bits is still recognised; float sources use only
# this relative roundoff bound.
_DUPLICATE_TOLERANCE = 1e-9

_SAMPLE_BITS = {
    "u8": 8,
    "s16": 16,
    "s32": 32,
    "s64": 64,
    "flt": 32,
    "dbl": 64,
}

_FLOAT_FORMATS = ("flt", "dbl")

_INFINITY = float("inf")

_NUMBER = r"(-?(?:\d+(?:\.\d*)?|\.\d+)|[-+]?inf|nan)"


@dataclass(frozen=True)
class StreamInfo:
    path: Path
    rate: int
    channels: Tuple[str, ...]
    layout: str
    sample_fmt: str
    bits: int
    is_float: bool
    declared_frames: Optional[int]


@dataclass(frozen=True)
class Scan:
    info: StreamInfo
    analysis: Analysis
    frames: int
    trim_start: int
    trim_end: int
    sections: Tuple[Tuple[int, int], ...]
    over_full_scale: int


@dataclass(frozen=True)
class _Measures:
    frames: int
    peaks: Tuple[float, ...]
    energies: Tuple[float, ...]
    trim_start: int
    trim_end: int
    sections: Tuple[Tuple[int, int], ...]
    duplicates: Tuple[Tuple[str, str], ...]
    over_full_scale: int


def probe(path: Path) -> StreamInfo:
    """Read the first audio stream's declared properties. Never decodes audio."""
    path = Path(path)
    args = [
        tool("ffprobe"),
        "-v", "error",
        "-hide_banner",
        "-select_streams", "a:0",
        "-show_entries",
        "stream=sample_rate,channels,channel_layout,sample_fmt,"
        "bits_per_raw_sample,duration_ts,time_base,duration",
        "-of", "json",
        "-i", str(path),
    ]
    stdout, stderr = _run(args, stdout_limit=_PROBE_OUTPUT_LIMIT)
    try:
        document = json.loads(stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise CaptureFailed(
            "ffprobe returned unreadable metadata for %s: %s" % (path, _stderr_text(stderr))
        ) from exc

    streams = document.get("streams") if isinstance(document, dict) else None
    if not streams:
        detail = _stderr_text(stderr)
        if not detail:
            detail = "the file has no audio stream"
        raise CaptureFailed("no audio stream in %s: %s" % (path, detail))
    stream = streams[0]
    if not isinstance(stream, dict):
        raise CaptureFailed("ffprobe returned malformed stream metadata for %s" % (path,))

    rate = _positive_int(stream.get("sample_rate"))
    count = _positive_int(stream.get("channels"))
    if rate is None:
        raise CaptureFailed("ffprobe reported no usable sample rate for %s" % (path,))
    if count is None:
        raise CaptureFailed("ffprobe reported no usable channel count for %s" % (path,))

    sample_fmt = stream.get("sample_fmt")
    if not isinstance(sample_fmt, str) or not sample_fmt:
        raise CaptureFailed("ffprobe reported no sample format for %s" % (path,))

    channels, layout = _stream_layout(stream.get("channel_layout"), count, path)
    bits, is_float = _stream_bits(sample_fmt, stream.get("bits_per_raw_sample"), path)
    declared = _declared_frames(stream, rate)
    return StreamInfo(
        path=path,
        rate=rate,
        channels=channels,
        layout=layout,
        sample_fmt=sample_fmt,
        bits=bits,
        is_float=is_float,
        declared_frames=declared,
    )


def scan(
    path: Path,
    threshold_db: float = -80.0,
    min_silence_s: float = 0.2,
    split_gap_s: float = 2.0,
    start_sample: int = 0,
    end_sample: Optional[int] = None,
) -> Scan:
    """Decode [start_sample, end_sample) once and describe the program in it.

    All returned sample positions are unpadded offsets from `start_sample`.
    Times in `Analysis` are relative to the same selected range.
    """
    threshold = _finite_float(threshold_db, "threshold_db")
    min_silence = _finite_float(min_silence_s, "min_silence_s")
    split_gap = _finite_float(split_gap_s, "split_gap_s")
    if min_silence < 0.0:
        raise UsageError("min_silence_s must not be negative")
    if split_gap < 0.0:
        raise UsageError("split_gap_s must not be negative")
    if not isinstance(start_sample, int) or isinstance(start_sample, bool):
        raise UsageError("start_sample must be an integer")
    if start_sample < 0:
        raise UsageError("start_sample must not be negative")
    if end_sample is not None:
        if not isinstance(end_sample, int) or isinstance(end_sample, bool):
            raise UsageError("end_sample must be an integer or None")
        if end_sample < start_sample:
            raise UsageError("end_sample must not precede start_sample")

    source = Path(path)
    info = probe(source)
    linear = 10.0 ** (threshold / 20.0)
    accumulator = _Accumulator(
        names=info.channels,
        linear=linear,
        quantization=_quantization_step(info),
        min_silence_samples=min_silence * info.rate,
        split_gap_samples=split_gap * info.rate,
    )
    filter_chain = _trim_filter(start_sample, end_sample)
    args = [
        tool("ffmpeg"),
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel", "error",
        "-i", str(source),
        "-map", "0:a:0",
        "-af", filter_chain,
        "-f", "f64le",
        "-c:a", "pcm_f64le",
        "pipe:1",
    ]
    _, stderr = _run(args, consume=accumulator.feed)
    measures = accumulator.finish(stderr)

    frame_count = measures.frames
    total_energy = sum(measures.energies)
    if total_energy < 0.0:
        total_energy = 0.0
    channels = []
    for index, name in enumerate(info.channels):
        peak = measures.peaks[index]
        energy = measures.energies[index]
        peak_dbfs = 20.0 * math.log10(peak) if peak > 0.0 else None
        rms_dbfs = None
        if frame_count > 0 and energy > 0.0:
            rms_dbfs = 10.0 * math.log10(energy / frame_count)
        channels.append(
            ChannelStats(
                name=name,
                peak_dbfs=peak_dbfs,
                rms_dbfs=rms_dbfs,
                active=peak >= linear,
                energy_share=(energy / total_energy) if total_energy > 0.0 else 0.0,
            )
        )

    if frame_count == 0:
        loudness = Loudness(None, None, None)
    else:
        loudness = _measure_loudness(source, filter_chain, stderr)
    duration = frame_count / info.rate
    if not measures.sections:
        leading = duration
        trailing = duration
    else:
        leading = measures.trim_start / info.rate
        trailing = (frame_count - measures.trim_end) / info.rate
    active_names = tuple(item.name for item in channels if item.active)
    analysis = Analysis(
        duration_s=duration,
        rate=info.rate,
        layout=info.layout,
        effective_layout=layout_name(active_names) if active_names else "",
        channels=tuple(channels),
        loudness=loudness,
        leading_silence_s=leading,
        trailing_silence_s=trailing,
        sections=tuple(
            (begin / info.rate, end / info.rate) for begin, end in measures.sections
        ),
        duplicates=measures.duplicates,
    )
    return Scan(
        info=info,
        analysis=analysis,
        frames=frame_count,
        trim_start=measures.trim_start,
        trim_end=measures.trim_end,
        sections=measures.sections,
        over_full_scale=measures.over_full_scale,
    )


class _Accumulator:
    """Fold decoded interleaved float64 chunks into bounded summary state."""

    __slots__ = (
        "_names",
        "_linear",
        "_quantization",
        "_min_samples",
        "_split_samples",
        "_channels",
        "_frame_bytes",
        "_carry",
        "_frames",
        "_peaks",
        "_energies",
        "_cross",
        "_mismatches",
        "_first_loud",
        "_pending_silence",
        "_section_start",
        "_sections",
        "_over_full_scale",
    )

    def __init__(
        self,
        names: Sequence[str],
        linear: float,
        quantization: float,
        min_silence_samples: float,
        split_gap_samples: float,
    ) -> None:
        self._names = tuple(names)
        self._linear = linear
        self._quantization = quantization
        self._min_samples = min_silence_samples
        self._split_samples = split_gap_samples
        self._channels = len(self._names)
        self._frame_bytes = 8 * self._channels
        self._carry = b""
        self._frames = 0
        self._peaks = [0.0] * self._channels
        self._energies = [0.0] * self._channels
        self._cross = [[0.0] * self._channels for _ in range(self._channels)]
        self._mismatches = [[0] * self._channels for _ in range(self._channels)]
        self._first_loud = None  # type: Optional[int]
        self._pending_silence = 0
        self._section_start = 0
        self._sections = []  # type: List[Tuple[int, int]]
        self._over_full_scale = 0

    def feed(self, chunk: bytes) -> None:
        data = self._carry + chunk if self._carry else chunk
        usable = len(data) - (len(data) % self._frame_bytes)
        if usable == 0:
            self._carry = data
            return
        self._carry = data[usable:]
        samples = array.array("d")
        samples.frombytes(memoryview(data)[:usable])
        if sys.byteorder != "little":
            samples.byteswap()
        self._fold(samples)

    def _fold(self, samples: "array.array[float]") -> None:
        channels = self._channels
        peaks = self._peaks
        energies = self._energies
        cross = self._cross
        mismatches = self._mismatches
        linear = self._linear
        frame = self._frames
        first_loud = self._first_loud
        pending = self._pending_silence
        section_start = self._section_start
        sections = self._sections
        over = self._over_full_scale
        min_samples = self._min_samples
        split_samples = self._split_samples

        for base in range(0, len(samples), channels):
            loud = False
            for channel in range(channels):
                value = samples[base + channel]
                magnitude = -value if value < 0.0 else value
                if magnitude > peaks[channel]:
                    peaks[channel] = magnitude
                energies[channel] += value * value
                if 1.0 < magnitude < _INFINITY:
                    over += 1
                if magnitude >= linear:
                    loud = True
            if channels > 1:
                for left in range(channels):
                    left_value = samples[base + left]
                    left_zero = left_value == 0.0
                    row = cross[left]
                    mismatch_row = mismatches[left]
                    for right in range(left + 1, channels):
                        right_value = samples[base + right]
                        row[right] += left_value * right_value
                        if left_zero != (right_value == 0.0):
                            mismatch_row[right] += 1
            if loud:
                if first_loud is None:
                    first_loud = frame
                    if _at_least(frame, min_samples):
                        section_start = frame
                    else:
                        section_start = 0
                elif pending > 0 and _at_least(pending, split_samples):
                    sections.append((section_start, frame - pending))
                    section_start = frame
                pending = 0
            elif first_loud is not None:
                pending += 1
            frame += 1

        self._frames = frame
        self._first_loud = first_loud
        self._pending_silence = pending
        self._section_start = section_start
        self._over_full_scale = over

    def finish(self, stderr: bytes) -> _Measures:
        if self._carry:
            raise CaptureFailed(
                "ffmpeg returned a truncated PCM stream (%d trailing bytes): %s"
                % (len(self._carry), _stderr_text(stderr) or "no diagnostic output")
            )
        frames = self._frames
        peaks = tuple(self._peaks)
        energies = tuple(self._energies)
        duplicates = self._duplicates(peaks, energies, frames)

        if self._first_loud is None:
            trim_start = 0
            trim_end = 0
            sections = ()  # type: Tuple[Tuple[int, int], ...]
        else:
            first_loud = self._first_loud
            trim_start = first_loud if _at_least(first_loud, self._min_samples) else 0
            last_loud = frames - 1 - self._pending_silence
            if _at_least(self._pending_silence, self._min_samples):
                trim_end = last_loud + 1
            else:
                trim_end = frames
            sections = tuple(self._sections) + ((self._section_start, trim_end),)

        return _Measures(
            frames=frames,
            peaks=peaks,
            energies=energies,
            trim_start=trim_start,
            trim_end=trim_end,
            sections=sections,
            duplicates=duplicates,
            over_full_scale=self._over_full_scale,
        )

    def _duplicates(
        self,
        peaks: Tuple[float, ...],
        energies: Tuple[float, ...],
        frames: int,
    ) -> Tuple[Tuple[str, str], ...]:
        found = []
        for left in range(self._channels):
            if peaks[left] <= 0.0 or energies[left] <= 0.0:
                continue
            for right in range(left + 1, self._channels):
                if peaks[right] <= 0.0 or energies[right] <= 0.0:
                    continue
                if self._mismatches[left][right]:
                    continue
                cross = self._cross[left][right]
                if cross <= 0.0:
                    continue
                gain = cross / energies[left]
                residual = energies[right] - gain * cross
                if residual < 0.0:
                    residual = 0.0
                allowed = _DUPLICATE_TOLERANCE * energies[right]
                if self._quantization > 0.0:
                    # Integer PCM lands on exact multiples of one step. A gain
                    # copy rounds both channels independently; allow that
                    # quantisation floor in addition to the float roundoff.
                    allowed += (
                        frames
                        * self._quantization
                        * self._quantization
                        * (1.0 + gain * gain)
                    )
                if residual <= allowed:
                    found.append((self._names[left], self._names[right]))
        return tuple(found)


def _at_least(count: int, threshold: float) -> bool:
    return count >= threshold - _SAMPLE_EPS


def _quantization_step(info: StreamInfo) -> float:
    """LSB of integer PCM samples after ffmpeg normalises them to [-1, 1)."""
    if info.is_float or info.bits <= 0 or info.bits > 62:
        return 0.0
    return math.ldexp(1.0, 1 - info.bits)


def _trim_filter(start_sample: int, end_sample: Optional[int]) -> str:
    if end_sample is None:
        trimmed = "atrim=start_sample=%d" % start_sample
    else:
        trimmed = "atrim=start_sample=%d:end_sample=%d" % (start_sample, end_sample)
    return trimmed + ",asetpts=N/SR/TB"


def _measure_loudness(path: Path, filter_chain: str, previous_stderr: bytes) -> Loudness:
    args = [
        tool("ffmpeg"),
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel", "info",
        "-i", str(path),
        "-map", "0:a:0",
        "-af", filter_chain + ",ebur128=peak=true",
        "-f", "null",
        "-",
    ]
    _, stderr = _run(args)
    text = stderr.decode("utf-8", "replace")
    integrated_text = _summary_section(
        text, "Integrated loudness:", ("Loudness range:", "True peak:")
    )
    range_text = _summary_section(text, "Loudness range:", ("True peak:",))
    peak_text = _summary_section(text, "True peak:", ())
    if not integrated_text or not peak_text:
        detail = _stderr_text(stderr) or _stderr_text(previous_stderr)
        raise CaptureFailed(
            "ffmpeg did not report EBU R128 loudness for %s: %s" % (path, detail)
        )

    integrated = _summary_number(integrated_text, r"\bI:\s*" + _NUMBER + r"\s+LUFS")
    if integrated is not None and (not math.isfinite(integrated) or integrated <= -70.0):
        integrated = None

    loudness_range = _summary_number(range_text, r"\bLRA:\s*" + _NUMBER + r"\s+LU")
    if integrated is None or loudness_range is None or not math.isfinite(loudness_range):
        loudness_range = None

    true_peak = _summary_number(peak_text, r"\bPeak:\s*" + _NUMBER + r"\s+(?:dBFS|dBTP)")
    if true_peak is not None and not math.isfinite(true_peak):
        true_peak = None
    return Loudness(
        integrated_lufs=integrated,
        range_lu=loudness_range,
        true_peak_dbtp=true_peak,
    )


def _summary_section(text: str, header: str, endings: Sequence[str]) -> str:
    lowered = text.lower()
    index = lowered.rfind(header.lower())
    if index < 0:
        return ""
    section = text[index:]
    lowered_section = lowered[index:]
    for ending in endings:
        stop = lowered_section.find(ending.lower())
        if stop >= 0:
            section = section[:stop]
            lowered_section = lowered_section[:stop]
    return section


def _summary_number(text: str, pattern: str) -> Optional[float]:
    if not text:
        return None
    match = re.search(pattern, text, re.IGNORECASE)
    if match is None:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _stream_layout(
    declared: object, count: int, path: Path
) -> Tuple[Tuple[str, ...], str]:
    if isinstance(declared, str) and declared:
        try:
            channels = layout_channels(declared)
        except ValueError:
            channels = ()
        if len(channels) == count:
            return channels, layout_name(channels)
    default = FFMPEG_DEFAULT_LAYOUT.get(count)
    if default is not None:
        return layout_channels(default), default
    raise CaptureFailed(
        "cannot name the %d channels of %s: ffprobe reported layout %r"
        % (count, path, declared)
    )


def _stream_bits(
    sample_fmt: str, declared_bits: object, path: Path
) -> Tuple[int, bool]:
    base = sample_fmt.rstrip("p").lower()
    is_float = base in _FLOAT_FORMATS
    bits = _positive_int(declared_bits)
    if bits is None:
        bits = _SAMPLE_BITS.get(base)
    if bits is None:
        raise CaptureFailed(
            "cannot size the %r samples of %s" % (sample_fmt, path)
        )
    return bits, is_float


def _declared_frames(stream: dict, rate: int) -> Optional[int]:
    duration_ts = _integer(stream.get("duration_ts"))
    if duration_ts is not None and duration_ts >= 0:
        timebase = _timebase(stream.get("time_base"))
        if timebase is not None:
            numerator, denominator = timebase
            total = duration_ts * rate * numerator
            whole, remainder = divmod(total, denominator)
            if remainder * 2 >= denominator:
                whole += 1
            return whole
    duration = stream.get("duration")
    if isinstance(duration, str):
        try:
            seconds = float(duration)
        except ValueError:
            seconds = -1.0
        if seconds >= 0.0 and math.isfinite(seconds):
            return int(round(seconds * rate))
    return None


def _timebase(value: object) -> Optional[Tuple[int, int]]:
    if not isinstance(value, str) or "/" not in value:
        return None
    numerator_text, denominator_text = value.split("/", 1)
    try:
        numerator = int(numerator_text)
        denominator = int(denominator_text)
    except ValueError:
        return None
    if numerator <= 0 or denominator <= 0:
        return None
    return numerator, denominator


def _positive_int(value: object) -> Optional[int]:
    integer = _integer(value)
    if integer is None or integer <= 0:
        return None
    return integer


def _integer(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        return None
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _finite_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UsageError("%s must be a real number" % name)
    number = float(value)
    if not math.isfinite(number):
        raise UsageError("%s must be finite" % name)
    return number


def _run(
    args: Sequence[str],
    consume: Optional[Callable[[bytes], None]] = None,
    stdout_limit: Optional[int] = None,
) -> Tuple[bytes, bytes]:
    """Run a tool, stream stdout, and return (stdout, bounded stderr tail)."""
    try:
        process = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
    except FileNotFoundError as exc:
        raise MissingDependency("%s is not installed or not on PATH" % args[0]) from exc
    except OSError as exc:
        raise CaptureFailed("could not run %s: %s" % (args[0], exc)) from exc

    stderr_parts = []  # type: List[bytes]
    reader = threading.Thread(
        target=_read_stderr_tail, args=(process.stderr, stderr_parts), daemon=True
    )
    reader.start()
    output = bytearray()
    overflow = None  # type: Optional[CaptureFailed]
    try:
        while True:
            block = process.stdout.read(_STDOUT_CHUNK)
            if not block:
                break
            if consume is not None:
                consume(block)
                continue
            if stdout_limit is not None and len(output) + len(block) > stdout_limit:
                overflow = CaptureFailed(
                    "%s produced more than %d bytes of output" % (args[0], stdout_limit)
                )
                process.kill()
                break
            output.extend(block)
    except BaseException:
        process.kill()
        raise
    finally:
        process.stdout.close()
        reader.join()
        code = process.wait()

    stderr = stderr_parts[0] if stderr_parts else b""
    if overflow is not None:
        raise overflow
    if code != 0:
        raise CaptureFailed(
            "%s failed with exit code %d: %s"
            % (args[0], code, _stderr_text(stderr) or "no diagnostic output")
        )
    return bytes(output), stderr


def _read_stderr_tail(stream, result: List[bytes]) -> None:
    tail = bytearray()
    try:
        while True:
            block = stream.read(8192)
            if not block:
                break
            tail.extend(block)
            if len(tail) > _STDERR_LIMIT:
                del tail[: len(tail) - _STDERR_LIMIT]
    finally:
        try:
            stream.close()
        except OSError:
            pass
        result.append(bytes(tail))


def _stderr_text(stderr: bytes) -> str:
    return stderr.decode("utf-8", "replace").strip()[-4000:]
