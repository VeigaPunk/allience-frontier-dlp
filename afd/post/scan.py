"""Streaming probe and analysis of one audio stream.

`probe` reads container metadata with ffprobe. `survey` decodes the selected
sample range once and reduces it block by block with whole-block primitives:
one integer mask turns a block into magnitudes, `max` of a channel slice gives
its peak, byte comparisons find digital silence. Python visits single samples
only inside the few blocks that hold a program boundary, which is what makes
every boundary exact. `Survey.measure` then describes any number of ranges
from the per-block table plus two ffmpeg filter graphs run side by side: one
sums the channel products, one measures EBU R128 loudness.

Memory does not depend on the length of the audio beyond that table: one peak
per channel and three more words per block.

The public result keeps both unpadded sample positions (`trim_start`,
`trim_end`, `sections`) and the `Analysis` contract whose times are relative to
the measured range.
"""
from __future__ import annotations

import array
import bisect
import functools
import json
import math
import operator
import re
import struct
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import combinations_with_replacement
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..contracts import (
    Analysis,
    CaptureFailed,
    ChannelStats,
    Loudness,
    MissingDependency,
    TargetNotFound,
    UsageError,
    tool,
)
from ..formats import FFMPEG_DEFAULT_LAYOUT, layout_channels, layout_name
from .pcm import raw_input_options

# Floating point slack for "this run is at least this many samples" comparisons.
# Durations such as 0.2 s do not convert exactly through binary floating point
# (0.2 * 8000 == 1600.0000000000002), while a run of exactly the requested
# number of samples must count. One nano-sample is far below real precision.
_SAMPLE_EPS = 1e-9

# Captured stderr is diagnostic only; keep a bounded tail per child.
_STDERR_LIMIT = 64 * 1024
_STDOUT_CHUNK = 1 << 20
_PROBE_OUTPUT_LIMIT = 8 << 20

# Frames reduced by one set of whole-block calls. A block is the unit of the
# boundary search, so it shrinks when `split_gap_s` is shorter than two blocks.
_BLOCK_FRAMES = 4096

# Ranges measured by one ffmpeg process, and channel products carried by one
# stream of its graph. Eight is the widest channel count every ffmpeg names.
_RANGE_BATCH = 16
_PRODUCT_GROUP = 8
_SUM_FILTERS = ("amultiply", "aintegral", "pan", "concat")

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

# Decoded sample formats that binary32 holds exactly; everything else is read
# as binary64.
_SINGLE_PRECISION = ("u8", "s16", "flt")

_UNNAMED_LAYOUT = re.compile(r"\d+ channels \(([^)]*)\)$")

_INFINITY = float("inf")
_ABOVE_FULL_SCALE = (1.0).__lt__
_IS_ZERO = (0.0).__eq__
_LITTLE_ENDIAN = sys.byteorder == "little"

_NUMBER = r"(-?(?:\d+(?:\.\d*)?|\.\d+)|[-+]?inf|nan)"

# (peak per channel, samples over full scale, zero-pattern labels or None)
_Stats = Tuple[List[float], int, Optional[Tuple[int, ...]]]

# Sum of the product of two channels over a range, by channel positions; (c, c)
# is the energy of c. Pairs with a digitally silent channel are left out.
_Sums = Dict[Tuple[int, int], float]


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
    input_options: Tuple[str, ...] = ()    # what ffmpeg is told to read `path` with

    @property
    def input(self) -> Tuple[str, ...]:
        return self.input_options + ("-i", str(self.path))


@dataclass(frozen=True)
class Scan:
    info: StreamInfo
    analysis: Analysis
    frames: int
    trim_start: int
    trim_end: int
    sections: Tuple[Tuple[int, int], ...]
    over_full_scale: int


def probe(path: Path, demuxer: Optional[str] = None) -> StreamInfo:
    """Read the first audio stream's declared properties. Never decodes audio.

    `demuxer` names the container instead of letting ffprobe detect it.
    `TargetNotFound` when there is nothing to work on: no such file, or a file
    in which ffprobe finds no audio stream it can describe. `CaptureFailed` is
    left for an audio stream that turns out to be broken.
    """
    path = Path(path)
    if not path.exists():
        raise TargetNotFound("no such file: %s" % (path,))
    if not path.is_file():
        raise TargetNotFound("not a file: %s" % (path,))
    args = [
        tool("ffprobe"),
        "-v", "error",
        "-hide_banner",
        "-select_streams", "a:0",
        "-show_entries",
        "stream=sample_rate,channels,channel_layout,sample_fmt,"
        "bits_per_raw_sample,duration_ts,time_base,duration",
        "-of", "json",
    ]
    if demuxer is not None:
        args += ["-f", demuxer]
    args += ["-i", str(path)]
    try:
        stdout, stderr = _run(args, stdout_limit=_PROBE_OUTPUT_LIMIT)
    except CaptureFailed as exc:
        # ffprobe refuses what it cannot open as media at all: text, an
        # unknown format, an unreadable file.
        raise TargetNotFound(
            "%s has no audio stream: ffprobe cannot read it as media (%s)"
            % (path, _last_line(str(exc)))
        ) from exc
    try:
        document = json.loads(stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise CaptureFailed(
            "ffprobe returned unreadable metadata for %s: %s" % (path, _stderr_text(stderr))
        ) from exc

    streams = document.get("streams") if isinstance(document, dict) else None
    if not streams:
        raise TargetNotFound("%s has no audio stream" % (path,))
    stream = streams[0]
    if not isinstance(stream, dict):
        raise CaptureFailed("ffprobe returned malformed stream metadata for %s" % (path,))

    rate = _positive_int(stream.get("sample_rate"))
    count = _positive_int(stream.get("channels"))
    sample_fmt = stream.get("sample_fmt")
    if rate is None or count is None or not isinstance(sample_fmt, str) or not sample_fmt:
        # An audio stream ffmpeg has no decoder for is listed without these.
        raise TargetNotFound(
            "%s has no audio stream that ffmpeg can decode" % (path,)
        )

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
        input_options=raw_input_options(tool("ffmpeg"), path, rate, count, layout),
    )


def survey(
    path: Path,
    threshold_db: float = -80.0,
    min_silence_s: float = 0.2,
    split_gap_s: float = 2.0,
    start_sample: int = 0,
    end_sample: Optional[int] = None,
    info: Optional[StreamInfo] = None,
) -> "Survey":
    """Decode [start_sample, end_sample) once and locate the program in it.

    All returned sample positions are unpadded offsets from `start_sample`.
    """
    threshold, min_silence, split_gap = _check_request(
        threshold_db, min_silence_s, split_gap_s, start_sample, end_sample
    )
    if info is None:
        info = probe(path)
    linear = 10.0 ** (threshold / 20.0)
    wide = info.sample_fmt.rstrip("p").lower() not in _SINGLE_PRECISION
    raw_format = "f64le" if wide else "f32le"
    reader = _BlockReader(
        channels=len(info.channels),
        width=8 if wide else 4,
        linear=linear,
        gap_samples=split_gap * info.rate,
    )
    args = [
        tool("ffmpeg"),
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel", "error",
        *info.input,
        "-map", "0:a:0",
        "-af", _trim_filter(start_sample, end_sample),
        "-f", raw_format,
        "-c:a", "pcm_" + raw_format,
        "pipe:1",
    ]
    _, stderr = _run(args, consume=reader.feed)
    reader.finish(stderr)

    frames = reader.frames
    min_samples = min_silence * info.rate
    if reader.first_loud is None:
        trim_start = 0
        trim_end = 0
        sections = ()  # type: Tuple[Tuple[int, int], ...]
    else:
        first_loud = reader.first_loud
        trim_start = first_loud if _at_least(first_loud, min_samples) else 0
        if _at_least(frames - reader.program_end, min_samples):
            trim_end = reader.program_end
        else:
            trim_end = frames
        bounds = []
        begin = trim_start
        for gap_start, gap_end in reader.gaps:
            bounds.append((begin, gap_start))
            begin = gap_end
        bounds.append((begin, trim_end))
        sections = tuple(bounds)
    return Survey(
        info=info,
        frames=frames,
        trim_start=trim_start,
        trim_end=trim_end,
        sections=sections,
        offset=start_sample,
        linear=linear,
        table=reader.table,
    )


def scan(
    path: Path,
    threshold_db: float = -80.0,
    min_silence_s: float = 0.2,
    split_gap_s: float = 2.0,
    start_sample: int = 0,
    end_sample: Optional[int] = None,
) -> Scan:
    """Describe the whole of [start_sample, end_sample).

    Times in `Analysis` are relative to the same selected range.
    """
    _check_request(threshold_db, min_silence_s, split_gap_s, start_sample, end_sample)
    info = probe(Path(path))
    with ThreadPoolExecutor(max_workers=1) as pool:
        # The loudness of the whole range does not depend on what the survey
        # finds, so the meter runs beside it instead of after it.
        meter = pool.submit(_measure_loudness, info, [(start_sample, end_sample)])
        try:
            found = survey(
                path,
                threshold_db=threshold_db,
                min_silence_s=min_silence_s,
                split_gap_s=split_gap_s,
                start_sample=start_sample,
                end_sample=end_sample,
                info=info,
            )
        except BaseException:
            meter.exception()
            raise
        if not found.frames:
            # ffmpeg has no summary for an empty stream; there is none to give.
            meter.exception()
            return found.measure(((0, 0),))[0]
        return found.measure(((0, found.frames),), loudness=meter.result())[0]


def _check_request(
    threshold_db: float,
    min_silence_s: float,
    split_gap_s: float,
    start_sample: int,
    end_sample: Optional[int],
) -> Tuple[float, float, float]:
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
    return threshold, min_silence, split_gap


class Survey:
    """Program boundaries of one decoded range and the table to measure it."""

    def __init__(
        self,
        info: StreamInfo,
        frames: int,
        trim_start: int,
        trim_end: int,
        sections: Tuple[Tuple[int, int], ...],
        offset: int,
        linear: float,
        table: "_Table",
    ) -> None:
        self.info = info
        self.frames = frames
        self.trim_start = trim_start
        self.trim_end = trim_end
        self.sections = sections
        self._offset = offset
        self._linear = linear
        self._table = table

    def outline(self, begin: int, end: int) -> Tuple[Tuple[str, ...], int]:
        """Active channels and over-full-scale samples of [begin, end).

        Read from the table alone, so it costs no pass over the file.
        """
        peaks, over_full_scale, _ = self._table.reduce(
            self._table.span(begin, end, self.frames)
        )
        active = tuple(
            name for name, peak in zip(self.info.channels, peaks) if peak >= self._linear
        )
        return active, over_full_scale

    def measure(
        self,
        ranges: Sequence[Tuple[int, int]],
        loudness: Optional[Sequence[Loudness]] = None,
    ) -> List[Scan]:
        """Analyse each [begin, end) on its own, as if it were the whole file.

        A range must start and end where the survey placed a boundary: the
        edges of the surveyed range, of the program and of its sections. All
        ranges share one decode for the channel sums and one for loudness,
        side by side. `loudness`, when the caller already has it, holds one
        entry per non-empty range.
        """
        spans = [self._table.span(begin, end, self.frames) for begin, end in ranges]
        audible = [
            (self._offset + begin, self._offset + end) for begin, end in ranges if end > begin
        ]
        # The survey already knows which channels are digital silence. The sink of a system or
        # `run` capture is mostly that, so neither measurement spends time on them.
        peaks = [self._table.reduce(span)[0] for span in spans]
        sounding = [
            channel for channel in range(len(self.info.channels))
            if any(row[channel] > 0.0 for row in peaks)
        ]
        if not audible:
            sums = []  # type: List[_Sums]
            meters = []  # type: List[Loudness]
        elif loudness is not None:
            sums = _measure_sums(self.info, audible, sounding)
            meters = list(loudness)
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                meter = pool.submit(_measure_loudness, self.info, audible, sounding)
                sums = _measure_sums(self.info, audible, sounding)
                meters = meter.result()
        measured = iter(zip(sums, meters))
        results = []
        for (begin, end), span in zip(ranges, spans):
            if end > begin:
                products, level = next(measured)
            else:
                products, level = {}, Loudness(None, None, None)
            results.append(self._describe(begin, end, span, products, level))
        return results

    def _describe(
        self,
        begin: int,
        end: int,
        span: Tuple[int, int],
        products: "_Sums",
        loudness: Loudness,
    ) -> Scan:
        info = self.info
        frames = end - begin
        peaks, over_full_scale, mismatched = self._table.reduce(span)
        energies = [
            products.get((channel, channel), 0.0) for channel in range(len(info.channels))
        ]
        total_energy = max(0.0, sum(energies))
        channels = []
        for index, name in enumerate(info.channels):
            peak = peaks[index]
            energy = energies[index]
            peak_dbfs = 20.0 * math.log10(peak) if peak > 0.0 else None
            rms_dbfs = None
            if frames > 0 and energy > 0.0:
                rms_dbfs = 10.0 * math.log10(energy / frames)
            channels.append(
                ChannelStats(
                    name=name,
                    peak_dbfs=peak_dbfs,
                    rms_dbfs=rms_dbfs,
                    active=peak >= self._linear,
                    energy_share=(energy / total_energy) if total_energy > 0.0 else 0.0,
                )
            )

        sections = tuple(
            (max(first, begin) - begin, min(last, end) - begin)
            for first, last in self.sections
            if first < end and last > begin
        )
        duration = frames / info.rate
        if sections:
            trim_start = sections[0][0]
            trim_end = sections[-1][1]
            leading = trim_start / info.rate
            trailing = (frames - trim_end) / info.rate
        else:
            trim_start = 0
            trim_end = 0
            leading = duration
            trailing = duration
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
            sections=tuple((first / info.rate, last / info.rate) for first, last in sections),
            duplicates=_duplicates(
                info.channels, peaks, energies, products, mismatched, frames,
                _quantization_step(info),
            ),
        )
        return Scan(
            info=info,
            analysis=analysis,
            frames=frames,
            trim_start=trim_start,
            trim_end=trim_end,
            sections=sections,
            over_full_scale=over_full_scale,
        )


class _Table:
    """Per-segment measurements, in stream order.

    A segment is one block, or the part of a block on one side of a program
    boundary, so every boundary the survey reports is a segment edge and a
    range between two boundaries is a run of whole segments.
    """

    __slots__ = ("starts", "peaks", "overs", "zeros")

    def __init__(self, channels: int) -> None:
        self.starts = array.array("q")
        self.peaks = [array.array("d") for _ in range(channels)]
        self.overs = array.array("q")
        # None while every channel has the same pattern of exact zeros in the
        # segment; otherwise one label per channel, equal for equal patterns.
        self.zeros = []  # type: List[Optional[Tuple[int, ...]]]

    def insert(self, index: int, start: int, stats: _Stats) -> None:
        peaks, overs, zeros = stats
        self.starts.insert(index, start)
        for column, peak in zip(self.peaks, peaks):
            column.insert(index, peak)
        self.overs.insert(index, overs)
        self.zeros.insert(index, zeros)

    def replace(self, index: int, stats: _Stats) -> None:
        peaks, overs, zeros = stats
        for column, peak in zip(self.peaks, peaks):
            column[index] = peak
        self.overs[index] = overs
        self.zeros[index] = zeros

    def span(self, begin: int, end: int, frames: int) -> Tuple[int, int]:
        """Segment indexes covering [begin, end), which must lie on edges."""
        starts = self.starts
        count = len(starts)
        first = bisect.bisect_left(starts, begin)
        last = bisect.bisect_left(starts, end)
        aligned = 0 <= begin <= end <= frames
        if aligned and begin < frames:
            aligned = first < count and starts[first] == begin
        if aligned and end < frames:
            aligned = last < count and starts[last] == end
        if not aligned:
            raise ValueError(
                "samples %d..%d are not delimited by surveyed boundaries" % (begin, end)
            )
        return first, last

    def reduce(self, span: Tuple[int, int]) -> Tuple[List[float], int, Set[Tuple[int, int]]]:
        """Peaks, over-full-scale count and zero-pattern mismatches of a span."""
        first, last = span
        if first >= last:
            return [0.0] * len(self.peaks), 0, set()
        peaks = [max(column[first:last]) for column in self.peaks]
        mismatched = set()  # type: Set[Tuple[int, int]]
        for labels in set(self.zeros[first:last]):
            if labels is None:
                continue
            for left in range(len(labels)):
                for right in range(left + 1, len(labels)):
                    if labels[left] != labels[right]:
                        mismatched.add((left, right))
        return peaks, sum(self.overs[first:last]), mismatched


class _BlockReader:
    """Turn the decoded PCM stream into a `_Table` and exact loud/silent edges.

    A frame is loud when any channel reaches the threshold. Only three things
    need a sample position: the first loud frame, the last one, and the two
    ends of every silent run long enough to separate sections. A run that long
    always swallows at least one whole silent block, because a block is never
    longer than half the gap, so runs are found from block peaks alone and
    only the loud blocks on either side of a candidate run are searched.
    """

    def __init__(
        self, channels: int, width: int, linear: float, gap_samples: float
    ) -> None:
        self._channels = channels
        self._width = width
        self._typecode = "d" if width == 8 else "f"
        self._linear = linear
        # Smallest silent run, in frames, that separates two sections.
        self._gap = max(1, int(math.ceil(gap_samples - _SAMPLE_EPS)))
        self._block_frames = max(1, min(_BLOCK_FRAMES, (self._gap + 1) // 2))
        self._frame_bytes = channels * width
        self._block_bytes = self._block_frames * self._frame_bytes
        self._pending = bytearray()
        self._silent_blocks = 0
        # Last loud block: magnitudes, first frame, index of its last segment.
        self._tail = None  # type: Optional[Tuple[array.array, int, int]]
        self.table = _Table(channels)
        self.frames = 0
        self.first_loud = None  # type: Optional[int]
        self.program_end = 0
        self.gaps = []  # type: List[Tuple[int, int]]

    def feed(self, chunk: bytes) -> None:
        pending = self._pending
        pending += chunk
        size = self._block_bytes
        if len(pending) < size:
            return
        data = bytes(pending)
        whole = len(data) - len(data) % size
        for offset in range(0, whole, size):
            self._block(data[offset:offset + size])
        self._pending = bytearray(data[whole:])

    def finish(self, stderr: bytes) -> None:
        rest = bytes(self._pending)
        self._pending = bytearray()
        if len(rest) % self._frame_bytes:
            raise CaptureFailed(
                "ffmpeg returned a truncated PCM stream (%d trailing bytes): %s"
                % (len(rest) % self._frame_bytes,
                   _stderr_text(stderr) or "no diagnostic output")
            )
        if rest:
            self._block(rest)
        if self._tail is not None:
            samples, start, _ = self._tail
            self.program_end = (
                start + _last_loud_frame(samples, self._channels, self._linear) + 1
            )
            self._split_tail(self.program_end)

    def _block(self, raw: bytes) -> None:
        channels = self._channels
        start = self.frames
        samples = _magnitudes(raw, self._width, self._typecode)
        stats = _reduce(samples, channels, self._width)
        self.frames = start + len(raw) // self._frame_bytes
        table = self.table
        if not max(stats[0]) >= self._linear:
            table.insert(len(table.starts), start, stats)
            if self.first_loud is not None:
                self._silent_blocks += 1
            return

        head = 0
        if self.first_loud is None:
            head = _first_loud_frame(samples, channels, self._linear)
            self.first_loud = start + head
        elif self._silent_blocks and self._longest_run() >= self._gap:
            tail_samples, tail_start, _ = self._tail
            gap_start = (
                tail_start + _last_loud_frame(tail_samples, channels, self._linear) + 1
            )
            first = _first_loud_frame(samples, channels, self._linear)
            if start + first - gap_start >= self._gap:
                self.gaps.append((gap_start, start + first))
                self._split_tail(gap_start)
                head = first
        if head:
            cut = head * channels
            table.insert(
                len(table.starts), start, _reduce(samples[:cut], channels, self._width)
            )
            table.insert(
                len(table.starts), start + head,
                _reduce(samples[cut:], channels, self._width),
            )
        else:
            table.insert(len(table.starts), start, stats)
        self._tail = (samples, start, len(table.starts) - 1)
        self._silent_blocks = 0

    def _longest_run(self) -> int:
        """Upper bound of the silent run that ends in the current loud block."""
        block = self._block_frames
        return self._silent_blocks * block + 2 * (block - 1)

    def _split_tail(self, boundary: int) -> None:
        """Make `boundary`, inside the last loud block, a segment edge."""
        samples, start, index = self._tail
        channels = self._channels
        if boundary >= start + len(samples) // channels:
            return
        table = self.table
        first = (table.starts[index] - start) * channels
        cut = (boundary - start) * channels
        table.replace(index, _reduce(samples[first:cut], channels, self._width))
        table.insert(index + 1, boundary, _reduce(samples[cut:], channels, self._width))


@functools.lru_cache(maxsize=8)
def _sign_mask(size: int, width: int) -> int:
    return int.from_bytes((b"\xff" * (width - 1) + b"\x7f") * (size // width), "little")


def _magnitudes(raw: bytes, width: int, typecode: str) -> "array.array[float]":
    """Absolute values of little-endian IEEE samples, without a sample loop."""
    size = len(raw)
    cleared = int.from_bytes(raw, "little") & _sign_mask(size, width)
    samples = array.array(typecode)
    samples.frombytes(cleared.to_bytes(size, "little"))
    if not _LITTLE_ENDIAN:
        samples.byteswap()
    return samples


def _reduce(samples: "array.array[float]", channels: int, width: int) -> _Stats:
    """Measure interleaved magnitudes with one slice per channel."""
    top = width - 1 if _LITTLE_ENDIAN else 0
    peaks = []
    marks = []  # type: List[object]
    overs = 0
    for channel in range(channels):
        column = samples[channel::channels]
        raw = column.tobytes()
        if raw == bytes(len(raw)):
            peaks.append(0.0)
            marks.append(True)
            continue
        peak = max(column)
        if peak != peak:
            # `max` returns a leading NaN; a NaN is neither loud nor a peak.
            peak = max([value for value in column if value == value] or [0.0])
        peaks.append(peak)
        if peak > 1.0:
            overs += sum(map(_ABOVE_FULL_SCALE, column)) - column.count(_INFINITY)
        mark = None
        # A zero sample has a zero top byte. So do values too small for any
        # real capture, hence the exact test behind this cheap one.
        if b"\0" in raw[top::width]:
            zeros = bytes(map(_IS_ZERO, column))
            if b"\1" in zeros:
                mark = zeros
        marks.append(mark)
    first = {}  # type: Dict[object, int]
    labels = tuple(first.setdefault(mark, index) for index, mark in enumerate(marks))
    return peaks, overs, labels if len(first) > 1 else None


def _first_loud_frame(samples: "array.array[float]", channels: int, linear: float) -> int:
    for position, value in enumerate(samples):
        if value >= linear:
            return position // channels
    raise CaptureFailed("no sample reaches the threshold in a block measured as loud")


def _last_loud_frame(samples: "array.array[float]", channels: int, linear: float) -> int:
    for position in range(len(samples) - 1, -1, -1):
        if samples[position] >= linear:
            return position // channels
    raise CaptureFailed("no sample reaches the threshold in a block measured as loud")


def _duplicates(
    names: Sequence[str],
    peaks: Sequence[float],
    energies: Sequence[float],
    products: "_Sums",
    mismatched: Set[Tuple[int, int]],
    frames: int,
    quantization: float,
) -> Tuple[Tuple[str, str], ...]:
    found = []
    for left in range(len(names)):
        if peaks[left] <= 0.0 or energies[left] <= 0.0:
            continue
        for right in range(left + 1, len(names)):
            if peaks[right] <= 0.0 or energies[right] <= 0.0:
                continue
            if (left, right) in mismatched:
                continue
            product = products[(left, right)]
            if product <= 0.0:
                continue
            gain = product / energies[left]
            residual = energies[right] - gain * product
            if residual < 0.0:
                residual = 0.0
            allowed = _DUPLICATE_TOLERANCE * energies[right]
            if quantization > 0.0:
                # Integer PCM lands on exact multiples of one step. A gain
                # copy rounds both channels independently; allow that
                # quantisation floor in addition to the float roundoff.
                allowed += frames * quantization * quantization * (1.0 + gain * gain)
            if residual <= allowed:
                found.append((names[left], names[right]))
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
    # A wide float CAF arrives in packets of 128 frames; whole blocks spare
    # everything behind the cut the cost of handling each of them.
    return trimmed + ",asetpts=N/SR/TB,asetnsamples=n=%d:p=0" % _BLOCK_FRAMES


def _measure_loudness(
    info: StreamInfo,
    ranges: Sequence[Tuple[int, Optional[int]]],
    sounding: Sequence[int] = (),
) -> List[Loudness]:
    """EBU R128 loudness of each absolute range; one meter per range.

    `sounding` are the positions of the channels that are not digital silence,
    when that is known. A meter that gets only those, under their own names,
    weighs them the same and reads the same.
    """
    meter = "ebur128=peak=true"
    if 0 < len(sounding) < len(info.channels):
        meter = "pan=%s|%s,%s" % (
            layout_name([info.channels[channel] for channel in sounding]),
            "|".join("c%d=c%d" % item for item in enumerate(sounding)),
            meter,
        )
    results = []  # type: List[Loudness]
    for first in range(0, len(ranges), _RANGE_BATCH):
        batch = ranges[first:first + _RANGE_BATCH]
        parts = _fan_out(len(batch))
        args = [
            tool("ffmpeg"),
            "-nostdin",
            "-hide_banner",
            "-nostats",
            "-loglevel", "info",
            *info.input,
            "-filter_complex",
        ]
        maps = []
        for index, (begin, end) in enumerate(batch):
            parts.append(
                "%s%s,%s[l%d]"
                % (_range_input(index, len(batch)), _trim_filter(begin, end), meter, index)
            )
            maps += ["-map", "[l%d]" % index]
        _, stderr = _run(args + [";".join(parts)] + maps + ["-f", "null", "-"])
        parsed = _parse_loudness(stderr, len(batch), info.path)
        if parsed is None:
            # Summaries that do not say which meter wrote them cannot be told
            # apart, so each range gets a process of its own.
            parsed = [_measure_loudness(info, [item], sounding)[0] for item in batch]
        results.extend(parsed)
    return results


def _measure_sums(
    info: StreamInfo, ranges: Sequence[Tuple[int, int]], sounding: Sequence[int]
) -> List[_Sums]:
    """Products of the `sounding` channels summed over each absolute range."""
    ffmpeg = tool("ffmpeg")
    pairs = list(combinations_with_replacement(sounding, 2))
    if not pairs:
        return [{} for _ in ranges]
    if not _has_sum_filters(ffmpeg):
        return _python_sums(info, ranges, pairs)
    groups = [
        pairs[first:first + _PRODUCT_GROUP]
        for first in range(0, len(pairs), _PRODUCT_GROUP)
    ]
    # The streams of all groups are joined, so they share one width.
    width = len(groups[0])
    slots = len(groups) * width
    results = []  # type: List[_Sums]
    for first in range(0, len(ranges), _RANGE_BATCH):
        batch = ranges[first:first + _RANGE_BATCH]
        args = [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-nostats",
            "-loglevel", "error",
            *info.input,
            "-filter_complex", _sums_graph(batch, groups),
            "-map", "[sums]",
            "-c:a", "pcm_f64le",
            "-f", "f64le",
            "pipe:1",
        ]
        stdout, stderr = _run(args, stdout_limit=_PROBE_OUTPUT_LIMIT)
        if len(stdout) != 8 * slots * len(batch):
            raise CaptureFailed(
                "ffmpeg returned %d bytes of channel sums for %s, expected %d: %s"
                % (len(stdout), info.path, 8 * slots * len(batch),
                   _stderr_text(stderr) or "no diagnostic output")
            )
        values = struct.unpack("<%dd" % (slots * len(batch)), stdout)
        for index in range(len(batch)):
            row = values[index * slots:(index + 1) * slots]
            # Only the last group is padded, so the padding follows the last pair.
            results.append(dict(zip(pairs, row)))
    return results


def _fan_out(count: int) -> List[str]:
    if count < 2:
        return []
    return ["[0:a:0]asplit=%d%s" % (count, "".join("[r%d]" % index for index in range(count)))]


def _range_input(index: int, count: int) -> str:
    return "[r%d]" % index if count > 1 else "[0:a:0]"


def _sums_graph(
    ranges: Sequence[Tuple[int, int]], groups: Sequence[Sequence[Tuple[int, int]]]
) -> str:
    """Filter graph that sums the channel products of every range in one decode.

    Each range is widened to binary64, multiplied channel by channel,
    integrated, and cut down to its last sample, which is the sum. The sums
    leave as one stream "[sums]": range by range, group by group.
    """
    width = len(groups[0])
    parts = _fan_out(len(ranges))
    sums = []
    for index, (begin, end) in enumerate(ranges):
        taps = "".join(
            "[a%d_%d][b%d_%d]" % (index, group, index, group) for group in range(len(groups))
        )
        parts.append(
            "%s%s,aformat=sample_fmts=dblp,asplit=%d%s"
            % (_range_input(index, len(ranges)), _trim_filter(begin, end),
               2 * len(groups), taps)
        )
        for group, members in enumerate(groups):
            padded = list(members) + [members[0]] * (width - len(members))
            for tap, side in (("a", 0), ("b", 1)):
                routes = "|".join(
                    "c%d=c%d" % (slot, pair[side]) for slot, pair in enumerate(padded)
                )
                parts.append(
                    "[%s%d_%d]pan=%s|%s[%sx%d_%d]"
                    % (tap, index, group, FFMPEG_DEFAULT_LAYOUT[width], routes, tap, index, group)
                )
            parts.append(
                "[ax%d_%d][bx%d_%d]amultiply,aintegral,atrim=start_sample=%d[s%d_%d]"
                % (index, group, index, group, end - begin - 1, index, group)
            )
            sums.append("[s%d_%d]" % (index, group))
    if len(sums) == 1:
        parts.append("%sanull[sums]" % sums[0])
    else:
        parts.append("%sconcat=n=%d:v=0:a=1[sums]" % ("".join(sums), len(sums)))
    return ";".join(parts)


@functools.lru_cache(maxsize=8)
def _has_sum_filters(ffmpeg: str) -> bool:
    """Whether this ffmpeg can sum channel products inside a filter graph."""
    try:
        listing = subprocess.run(
            [ffmpeg, "-hide_banner", "-filters"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return False
    names = set()
    for line in listing.stdout.decode("utf-8", "replace").splitlines():
        fields = line.split()
        if len(fields) >= 3 and "->" in fields[2]:
            names.add(fields[1])
    return listing.returncode == 0 and names.issuperset(_SUM_FILTERS)


def _python_sums(
    info: StreamInfo, ranges: Sequence[Tuple[int, int]], pairs: Sequence[Tuple[int, int]]
) -> List[_Sums]:
    """The sums of `_measure_sums` for an ffmpeg without the filters it needs."""
    channels = len(info.channels)
    frame_bytes = 8 * channels
    origin = min(begin for begin, _ in ranges)
    totals = [[0.0] * len(pairs) for _ in ranges]
    state = {"carry": b"", "frame": origin}

    def feed(chunk: bytes) -> None:
        data = state["carry"] + chunk
        usable = len(data) - len(data) % frame_bytes
        state["carry"] = data[usable:]
        if not usable:
            return
        samples = array.array("d")
        samples.frombytes(data[:usable])
        if not _LITTLE_ENDIAN:
            samples.byteswap()
        start = state["frame"]
        state["frame"] = stop = start + usable // frame_bytes
        for row, (begin, end) in zip(totals, ranges):
            first = max(begin, start)
            last = min(end, stop)
            if first >= last:
                continue
            part = samples[(first - start) * channels:(last - start) * channels]
            columns = [part[channel::channels] for channel in range(channels)]
            for slot, (left, right) in enumerate(pairs):
                row[slot] = sum(map(operator.mul, columns[left], columns[right]), row[slot])

    args = [
        tool("ffmpeg"),
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel", "error",
        *info.input,
        "-map", "0:a:0",
        "-af", _trim_filter(origin, max(end for _, end in ranges)),
        "-f", "f64le",
        "-c:a", "pcm_f64le",
        "pipe:1",
    ]
    _, stderr = _run(args, consume=feed)
    if state["carry"]:
        raise CaptureFailed(
            "ffmpeg returned a truncated PCM stream (%d trailing bytes): %s"
            % (len(state["carry"]), _stderr_text(stderr) or "no diagnostic output")
        )
    return [dict(zip(pairs, row)) for row in totals]


_LOUDNESS_SUMMARY = re.compile(r"(?:\[Parsed_ebur128_(\d+)[^\]\n]*\][ \t]*)?Summary:")


def _parse_loudness(stderr: bytes, count: int, path: Path) -> Optional[List[Loudness]]:
    """One `Loudness` per ebur128 instance, in the order the graph names them.

    ffmpeg prints the summaries when it tears a graph down, in no promised
    order, and older versions also print an empty one for a graph they build
    only to probe it. The filter index in each log prefix puts the summaries
    back in graph order, and the last one a meter prints is the real one.
    None when several meters cannot be told apart that way.
    """
    text = stderr.decode("utf-8", "replace")
    marks = list(_LOUDNESS_SUMMARY.finditer(text))
    if not marks:
        raise CaptureFailed(
            "ffmpeg did not report EBU R128 loudness for %s: %s"
            % (path, _stderr_text(stderr) or "no diagnostic output")
        )
    latest = {}  # type: Dict[Optional[str], str]
    for position, mark in enumerate(marks):
        stop = marks[position + 1].start() if position + 1 < len(marks) else len(text)
        latest[mark.group(1)] = text[mark.end():stop]
    if count == 1:
        summaries = [text[marks[-1].end():]]
    elif None in latest or len(latest) != count:
        return None
    else:
        # Filters are numbered in graph order, which is range order.
        summaries = [latest[tag] for tag in sorted(latest, key=int)]
    return [_loudness(summary, stderr, path) for summary in summaries]


def _loudness(text: str, stderr: bytes, path: Path) -> Loudness:
    integrated_text = _summary_section(
        text, "Integrated loudness:", ("Loudness range:", "True peak:")
    )
    range_text = _summary_section(text, "Loudness range:", ("True peak:",))
    peak_text = _summary_section(text, "True peak:", ())
    if not integrated_text or not peak_text:
        raise CaptureFailed(
            "ffmpeg did not report EBU R128 loudness for %s: %s"
            % (path, _stderr_text(stderr))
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
        # ffprobe spells a layout without a name "4 channels (FL+FR+LFE+BC)".
        unnamed = _UNNAMED_LAYOUT.match(declared)
        try:
            channels = layout_channels(unnamed.group(1) if unnamed else declared)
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


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else "no diagnostic output"


def _stderr_text(stderr: bytes) -> str:
    return stderr.decode("utf-8", "replace").strip()[-4000:]
