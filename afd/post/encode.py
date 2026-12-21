"""Codec negotiation, sample-based encoding and decode verification.

The tables here describe format limits. Runtime encoder and option discovery is
still required because FFmpeg builds routinely omit encoders or rename options.
"""
from __future__ import annotations

import array
import functools
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import warnings
from concurrent.futures import Executor
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple

from afd import contracts, formats
from .pcm import has_layout_api
from .scan import StreamInfo, probe


@dataclass(frozen=True)
class CodecSpec:
    encoder: str
    muxer: str
    suffix: str
    lossless: bool
    depths: Tuple[int, ...]
    max_channels: int
    layouts: Optional[Tuple[str, ...]] = None
    rates: Tuple[int, ...] = ()
    tags: bool = True


CODECS: Dict[str, CodecSpec] = {
    "flac": CodecSpec("flac", "flac", ".flac", True, (16, 24, 32), 8),
    "wav": CodecSpec("pcm_s16le", "wav", ".wav", True, (16, 24, 32), 64),
    "wavpack": CodecSpec("wavpack", "wv", ".wv", True, (16, 24, 32), 64),
    # The encoder, not MP4, is the limiting factor. In particular its 7.1
    # variant is 7.1(wide), not the usual back-plus-side 7.1.
    "alac": CodecSpec(
        "alac", "ipod", ".m4a", True, (16, 24), 8,
        ("mono", "stereo", "3.0", "4.0", "5.0", "5.1", "6.1(back)", "7.1(wide)"),
    ),
    "opus": CodecSpec("libopus", "opus", ".opus", False, (), 8, rates=(48000,)),
    "aac": CodecSpec(
        "aac", "ipod", ".m4a", False, (), 8,
        ("mono", "stereo", "2.1", "3.0", "3.0(back)", "3.1", "4.0", "quad",
         "4.1", "5.0", "5.1", "6.1(back)", "7.0", "7.1", "7.1(wide)"),
        rates=(96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
               16000, 12000, 11025, 8000, 7350),
    ),
    "eac3": CodecSpec(
        "eac3", "eac3", ".eac3", False, (), 6,
        ("mono", "stereo", "3.0", "quad(side)", "quad", "4.0", "5.0(side)",
         "5.0", "2.1", "3.1", "4.1", "5.1(side)", "5.1"),
        (48000, 44100, 32000),
        tags=False,
    ),
    "ac3": CodecSpec(
        "ac3", "ac3", ".ac3", False, (), 6,
        ("mono", "stereo", "3.0", "quad(side)", "quad", "4.0", "5.0(side)",
         "5.0", "2.1", "3.1", "4.1", "5.1(side)", "5.1"),
        (48000, 44100, 32000),
        tags=False,
    ),
}


@dataclass(frozen=True)
class EncodeResult:
    codec: str
    encoder: str
    container: str
    layout: str
    rate: int
    bits: Optional[int]
    samples: int
    duration_s: float
    source_samples: int
    source_rate: int
    warnings: Tuple[str, ...]
    notes: Tuple[str, ...] = ()


# Samples per frame handed on by the cut. The master's container decides how
# its audio is packetised (128 frames for an 8-channel float CAF, 4096 for a
# WAV) and the cut leaves a first frame of any length; everything after the
# cut must see neither, or dither and encoder blocks would follow the
# container instead of the samples.
_FRAME_SAMPLES = 4096

# Block sizes FLAC can signal without spelling them out, as ffmpeg lists them.
_FLAC_BLOCK_SIZES = (192, 576, 1152, 2304, 4608, 256, 512, 1024, 2048, 4096,
                     8192, 16384, 32768)

# Raw elementary streams: nothing but frames, so a reader has to guess the
# format from the content unless it is told.
_HEADERLESS = ("ac3", "eac3")

# ffmpeg's ALAC encoder sizes the packet of a short final frame for a single
# element header. With more than two channels there are several, and a final
# frame of one or two samples overflows the packet: ffmpeg aborts (measured
# with 4.4.1, 6.0.1 and n9.0.2, 3 to 8 channels, 16 and 24 bits). Anything
# under eight samples is treated as unsafe.
_ALAC_FRAME = 4096
_ALAC_SHORT_FRAME = 8


def _alac_short_tail(codec: str, channels: int, samples: int) -> int:
    """Samples missing for a final frame the ALAC encoder can compress; else 0."""
    if codec != "alac" or channels <= 2:
        return 0
    tail = samples % _ALAC_FRAME
    return _ALAC_SHORT_FRAME - tail if 0 < tail < _ALAC_SHORT_FRAME else 0


def widen_range(codec: str, channels: int, start: int, end: int,
                total: int) -> Tuple[int, int, Optional[str]]:
    """[start, end), or a few samples more where the codec needs them.

    Only padding grows, by samples of the master itself, and only when the
    master has them; the third item says so. A range that cannot grow is
    returned as it is and `encode` copes with it.
    """
    missing = _alac_short_tail(codec.lower(), channels, end - start)
    if not missing:
        return start, end, None
    if end + missing <= total:
        end += missing
    elif start >= missing:
        start -= missing
    else:
        return start, end, None
    return start, end, (
        "kept %d more samples of padding than pad_s asks for: ffmpeg's ALAC encoder "
        "cannot compress a multichannel file that ends on a frame of fewer than %d samples"
        % (missing, _ALAC_SHORT_FRAME)
    )


def _block_samples(codec: str, rate: int, channels: int) -> Optional[int]:
    """Samples per encoded block for the encoders that accept one from outside.

    The flac and wavpack encoders choose a block size only when none is set,
    and recent ffmpeg sets it to the length of the first frame it happens to
    deliver. That gave 95-sample FLAC blocks for a real capture and made
    WavPack refuse anything under 128. These are the sizes the two encoders
    choose by themselves, so the file is the same with every ffmpeg.
    """
    if codec == "flac":
        limit = rate * 105 // 1000
        return max([size for size in _FLAC_BLOCK_SIZES if size <= limit] or [192])
    if codec == "wavpack":
        block = rate if rate % 2 else rate // 2
        while block * channels > 150000:
            block //= 2
        while block * channels < 40000:
            block *= 2
        return block
    return None


def _run(command: Sequence[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            list(command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=False,
        )
    except FileNotFoundError as exc:
        raise contracts.MissingDependency("required executable not found: %s" % command[0]) from exc


def _tail(data: bytes, limit: int = 32768) -> str:
    return data[-limit:].decode("utf-8", "replace").strip()


def _listed(ffmpeg: str, what: str, flag: str) -> FrozenSet[str]:
    """Names in `ffmpeg -<what>` whose flags column starts with `flag`."""
    result = _run((ffmpeg, "-hide_banner", "-" + what))
    if result.returncode:
        raise contracts.MissingDependency(
            "cannot query ffmpeg %s: %s" % (what, _tail(result.stderr)))
    rows = (line.split() for line in result.stdout.decode("utf-8", "replace").splitlines())
    return frozenset(row[1] for row in rows if len(row) >= 2 and row[0].startswith(flag))


@functools.lru_cache(maxsize=8)
def _encoders(ffmpeg: str) -> FrozenSet[str]:
    return _listed(ffmpeg, "encoders", "A")


@functools.lru_cache(maxsize=8)
def _muxers(ffmpeg: str) -> FrozenSet[str]:
    return _listed(ffmpeg, "muxers", "E")


@functools.lru_cache(maxsize=8)
def ffmpeg_version(ffmpeg: str) -> str:
    result = _run((ffmpeg, "-hide_banner", "-version"))
    if result.returncode:
        return "unknown"
    line = result.stdout.decode("utf-8", "replace").splitlines()
    return line[0] if line else "unknown"


def ask_ahead(pool: Executor) -> None:
    """Have ffmpeg asked now, on `pool`, what `encode` and the manifest need to know later.

    The answers are cached. A query that fails here fails again, and is reported, where its
    answer is used.
    """
    ffmpeg = contracts.tool("ffmpeg")
    for query in (_encoders, _muxers, ffmpeg_version):
        pool.submit(query, ffmpeg)


def _encoder_for(ffmpeg: str, codec: str) -> str:
    spec = CODECS[codec]
    available = _encoders(ffmpeg)
    if codec == "opus":
        if "libopus" in available:
            return "libopus"
        if "opus" in available:
            return "opus"
        raise contracts.MissingDependency("ffmpeg has no Opus encoder (need libopus or opus)")
    if spec.encoder not in available:
        raise contracts.MissingDependency(
            "ffmpeg encoder %r needed for %s is not installed" % (spec.encoder, codec)
        )
    return spec.encoder


def _codec_spec(codec: str) -> CodecSpec:
    try:
        return CODECS[codec]
    except KeyError as exc:
        raise contracts.UsageError(
            "unknown codec %r; choose %s" % (codec, ", ".join(sorted(CODECS)))
        ) from exc


def default_suffix(codec: str) -> str:
    return _codec_spec(codec).suffix


# Opus mapping family 1 defines exactly one surround layout per channel count;
# any other one would silently be given that map.
_OPUS_SURROUND = ("3.0", "quad", "5.0", "5.1", "6.1", "7.1")


def _layout_supported(codec: str, encoder: str, layout: str, channels: int) -> bool:
    spec = CODECS[codec]
    if channels > spec.max_channels:
        return False
    if encoder == "opus" and channels > 2:
        return False
    if codec == "opus" and channels > 2:
        return layout in _OPUS_SURROUND
    return spec.layouts is None or layout in spec.layouts


def _alternatives(ffmpeg: str, layout: str, channels: int, excluded: str) -> List[str]:
    result = []
    for name, spec in CODECS.items():
        if name == excluded or not spec.lossless:
            continue
        try:
            encoder = _encoder_for(ffmpeg, name)
        except contracts.MissingDependency:
            continue
        if _layout_supported(name, encoder, layout, channels):
            result.append(name)
    return result


def _validate_layout(ffmpeg: str, codec: str, encoder: str, layout: str,
                     channels: Tuple[str, ...]) -> None:
    if _layout_supported(codec, encoder, layout, len(channels)):
        return
    alternatives = _alternatives(ffmpeg, layout, len(channels), codec)
    suggestion = "; lossless codecs that can hold it: %s" % ", ".join(alternatives) if alternatives else ""
    raise contracts.UsageError(
        "codec %r cannot hold layout %r (%d channels) without remixing%s"
        % (codec, layout, len(channels), suggestion)
    )


def _target_rate(codec: str, source_rate: int) -> int:
    rates = CODECS[codec].rates
    if not rates or source_rate in rates:
        return source_rate
    # The nearest supported rate, preferring the higher one on a tie.
    return min(rates, key=lambda rate: (abs(rate - source_rate), -rate))


def _depth(codec: str, info: StreamInfo, requested: Optional[int]) -> Optional[int]:
    spec = CODECS[codec]
    if not spec.lossless:
        if requested is not None:
            raise contracts.UsageError("bits applies only to lossless codecs, not %s" % codec)
        return None
    if requested is not None and requested not in (16, 24, 32):
        raise contracts.UsageError("bits must be 16, 24 or 32")
    if requested is not None and requested not in spec.depths:
        raise contracts.UsageError(
            "codec %r supports bit depths %s, not %d"
            % (codec, ", ".join(str(v) for v in spec.depths), requested)
        )
    if requested is not None:
        return requested
    if codec in ("wav", "wavpack"):
        return min(max(info.bits, 16), 32)
    # Integer FLAC and ALAC store at most 24 useful bits from a float capture
    # by default. A 32-bit integer representation must be explicitly requested.
    return min(max(info.bits, 16), 24)


def _sample_format(codec: str, info: StreamInfo, bits: Optional[int]) -> Optional[str]:
    if bits is None:
        return "flt"
    if codec in ("wav", "wavpack") and info.is_float and bits == 32:
        return "flt"
    return "s16" if bits == 16 else "s32"


def _pcm_encoder(codec: str, sample_format: str, bits: int) -> str:
    if codec != "wav":
        return CODECS[codec].encoder
    if sample_format == "flt":
        return "pcm_f32le"
    return {16: "pcm_s16le", 24: "pcm_s24le", 32: "pcm_s32le"}[bits]


def _encoder_sample_format(encoder: str, sample_format: str) -> str:
    if encoder in ("wavpack", "alac", "aac", "ac3", "eac3", "opus"):
        return sample_format + "p"
    return sample_format


def _filters(start: int, end: int, source: StreamInfo, target_layout: str,
             fold_indices: Optional[Tuple[int, ...]], downmix: bool,
             target_rate: int, sample_format: Optional[str], bits: Optional[int],
             dither: bool, layout_api: bool) -> str:
    chain = [
        "atrim=start_sample=%d:end_sample=%d" % (start, end),
        "asetpts=N/SR/TB",
        "asetnsamples=n=%d:p=0" % _FRAME_SAMPLES,
    ]
    if fold_indices is not None:
        mappings = ["c%d=c%d" % (new, old) for new, old in enumerate(fold_indices)]
        chain.append("pan=%s|%s" % (target_layout, "|".join(mappings)))
    resample = []
    if downmix:
        # The output layout option was renamed with the layout API. dbl
        # prevents an intermediate float32 clipping stage before the standard
        # downmix matrix.
        resample.extend((
            ("ochl=" if layout_api else "ocl=") + target_layout,
            "internal_sample_fmt=dblp",
        ))
    if target_rate != source.rate:
        resample.append("osr=%d" % target_rate)
    if sample_format is not None:
        resample.append("osf=" + sample_format)
    if dither and bits is not None:
        resample.extend(("output_sample_bits=%d" % bits, "dither_method=triangular_hp"))
    if resample:
        chain.append("aresample=" + ":".join(resample))
    return ",".join(chain)


def _base_command(ffmpeg: str, source: Sequence[str]) -> List[str]:
    """`source` is the input: its path behind `-i` and any options for reading it."""
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", *source,
            "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1"]


def _decode_command(ffmpeg: str, path: Path, raw_format: str,
                    demuxer: Optional[str] = None) -> List[str]:
    named = ("-f", demuxer) if demuxer is not None else ()
    return _base_command(ffmpeg, (*named, "-i", str(path))) + [
        "-acodec", "pcm_" + raw_format, "-f", raw_format, "pipe:1",
    ]


def _reference_command(ffmpeg: str, source: StreamInfo, filter_chain: str,
                       raw_format: str) -> List[str]:
    return _base_command(ffmpeg, source.input) + [
        "-af", filter_chain, "-acodec", "pcm_" + raw_format, "-flags:a", "+bitexact",
        "-f", raw_format, "pipe:1",
    ]


def _popen(command: Sequence[str]) -> subprocess.Popen:
    try:
        return subprocess.Popen(
            list(command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise contracts.MissingDependency("required executable not found: %s" % command[0]) from exc


def _finish_process(process: subprocess.Popen, purpose: str) -> None:
    stderr = process.stderr.read() if process.stderr is not None else b""
    if process.stderr is not None:
        process.stderr.close()
    code = process.wait()
    if code:
        raise contracts.CaptureFailed("%s: %s" % (purpose, _tail(stderr)))


def _verify_lossless(ffmpeg: str, master: StreamInfo, output: Path, filter_chain: str,
                     raw_format: str, channels: int) -> int:
    expected = _popen(_reference_command(ffmpeg, master, filter_chain, raw_format))
    actual = _popen(_decode_command(ffmpeg, output, raw_format))
    frame_bytes = {"s16le": 2, "s24le": 3, "s32le": 4, "f32le": 4}[raw_format] * channels
    block_bytes = frame_bytes * 4096
    frames = 0
    try:
        while True:
            want = expected.stdout.read(block_bytes) if expected.stdout is not None else b""
            got = actual.stdout.read(block_bytes) if actual.stdout is not None else b""
            if want != got:
                common = min(len(want), len(got))
                offset = next((i for i in range(common) if want[i] != got[i]), common)
                absolute = frames * frame_bytes + offset
                sample = absolute // frame_bytes
                channel = (absolute % frame_bytes) // (frame_bytes // channels)
                raise contracts.CaptureFailed(
                    "lossless verification failed at output sample %d, channel %d"
                    % (sample, channel)
                )
            if not want:
                break
            if len(want) % frame_bytes:
                raise contracts.CaptureFailed("lossless verification returned a partial PCM frame")
            frames += len(want) // frame_bytes
    finally:
        for process in (expected, actual):
            if process.stdout is not None:
                process.stdout.close()
        try:
            _finish_process(expected, "cannot build lossless verification reference")
        finally:
            _finish_process(actual, "cannot decode encoded output for verification")
    return frames


def _count_decoded(ffmpeg: str, output: Path, channels: int,
                   demuxer: Optional[str]) -> int:
    process = _popen(_decode_command(ffmpeg, output, "f32le", demuxer))
    frames = 0
    remainder = b""
    frame_bytes = channels * 4
    try:
        while True:
            data = process.stdout.read(65536) if process.stdout is not None else b""
            if not data:
                break
            data = remainder + data
            whole = len(data) - len(data) % frame_bytes
            frames += whole // frame_bytes
            remainder = data[whole:]
    finally:
        if process.stdout is not None:
            process.stdout.close()
        _finish_process(process, "cannot decode encoded output for verification")
    if remainder:
        raise contracts.CaptureFailed("encoded output decode returned a partial PCM frame")
    return frames


def _measure_over_scale(ffmpeg: str, master: StreamInfo, filter_chain: str,
                        channels: int) -> int:
    """Count overs after fold/downmix but before integer quantization."""
    command = _base_command(ffmpeg, master.input) + [
        "-af", filter_chain, "-acodec", "pcm_f64le", "-f", "f64le", "pipe:1",
    ]
    process = _popen(command)
    count = 0
    frame_bytes = channels * 8
    pending = b""
    try:
        while True:
            data = process.stdout.read(1 << 20) if process.stdout is not None else b""
            if not data:
                break
            data = pending + data
            whole = len(data) - len(data) % 8
            values = array.array("d")
            values.frombytes(data[:whole])
            if sys.byteorder != "little":
                values.byteswap()
            # Samples are visited one by one only in a chunk that has overs.
            if values and (max(values) > 1.0 or min(values) < -1.0):
                count += sum(1 for value in values if math.isfinite(value) and abs(value) > 1.0)
            pending = data[whole:]
    finally:
        if process.stdout is not None:
            process.stdout.close()
        _finish_process(process, "cannot measure downmix clipping")
    if pending or frame_bytes <= 0:
        raise contracts.CaptureFailed("downmix measurement returned a partial PCM frame")
    return count


def encode(output: Path, info: StreamInfo, start: int, end: int,
           target_channels: Tuple[str, ...], options: contracts.PostOptions,
           fold_indices: Optional[Tuple[int, ...]], downmix: bool,
           source_over_scale: int, reported: Sequence[str] = (),
           noted: Sequence[str] = ()) -> EncodeResult:
    """Encode [start, end) of the master and verify the result by decoding it.

    The file is written beside `output` under a temporary name and takes its name only once it
    has been verified, so `output` is never a partial or unchecked file.

    `fold_indices` are the master positions of `target_channels` when some
    channels are left out; `reported` and `noted` are warnings and notes the
    caller already has.

    A warning says that the result deviates from what was asked or that signal
    was lost, and is also raised as `RuntimeWarning`. A note records a choice
    made by default and stays in the result.
    """
    codec = options.codec.lower()
    spec = _codec_spec(codec)
    ffmpeg = contracts.tool("ffmpeg")
    encoder = CODECS[codec].encoder if codec == "wav" else _encoder_for(ffmpeg, codec)
    target_layout = formats.layout_name(target_channels)
    _validate_layout(ffmpeg, codec, encoder, target_layout, target_channels)
    if spec.muxer not in _muxers(ffmpeg):
        raise contracts.MissingDependency(
            "ffmpeg muxer %r needed for %s is not installed" % (spec.muxer, codec)
        )
    if options.tags and not spec.tags:
        raise contracts.UsageError("a %s file cannot hold tags" % codec)
    bits = _depth(codec, info, options.bits)
    sample_format = _sample_format(codec, info, bits)
    rate = _target_rate(codec, info.rate)
    if codec == "wav":
        encoder = _pcm_encoder(codec, sample_format or "s32", bits or 16)
        if encoder not in _encoders(ffmpeg):
            raise contracts.MissingDependency(
                "ffmpeg encoder %r needed for %d-bit WAV is not installed" % (encoder, bits or 16)
            )
    dither = bool(spec.lossless and bits is not None and bits < info.bits and sample_format != "flt")
    layout_api = has_layout_api(ffmpeg)
    filter_chain = _filters(
        start, end, info, target_layout, fold_indices, downmix, rate,
        sample_format, bits, dither, layout_api,
    )
    messages = list(reported)
    notes = list(noted)
    if rate != info.rate:
        messages.append(
            "%s supports only fixed sample rates; resampled %d Hz to %d Hz"
            % (codec, info.rate, rate)
        )
    if dither and options.bits is None:
        notes.append(
            "%d-bit %s source stored as %d-bit integer, the default for %s, "
            "with triangular high-pass dither"
            % (info.bits, "float" if info.is_float else "integer", bits, codec)
        )
    elif dither:
        messages.append("reduced %d-bit source to %d-bit integer with triangular high-pass dither"
                        % (info.bits, bits))
    if source_over_scale and sample_format != "flt":
        messages.append(
            "%d source samples exceed full scale and will be clipped by integer encoding"
            % source_over_scale
        )
    if downmix:
        # Measure the float-domain matrix separately: an integer output can no
        # longer reveal that clipping happened during the downmix itself.
        prequant = _filters(start, end, info, target_layout, fold_indices, True,
                            info.rate, "dblp", None, False, layout_api)
        overs = _measure_over_scale(ffmpeg, info, prequant, len(target_channels))
        if overs:
            messages.append("downmix exceeds full scale at %d samples; clipping may occur" % overs)

    output.parent.mkdir(parents=True, exist_ok=True)
    command = _base_command(ffmpeg, info.input) + ["-af", filter_chain, "-c:a", encoder]
    block = _block_samples(codec, rate, len(target_channels))
    if block is not None:
        command += ["-frame_size", str(block)]
    if _alac_short_tail(codec, len(target_channels), end - start):
        # The range could not grow (see widen_range). Level 0 stores every
        # frame verbatim, which the encoder sizes correctly.
        command += ["-compression_level", "0"]
        notes.append(
            "stored as uncompressed ALAC: ffmpeg's ALAC encoder cannot compress a "
            "multichannel file that ends on a frame of fewer than %d samples"
            % _ALAC_SHORT_FRAME
        )
    if codec == "opus" and encoder == "libopus" and len(target_channels) > 2:
        # Without an explicit family, libopus 5.0/6.1 uses a different input
        # order and moves FC/surrounds to the wrong decoded positions.
        command += ["-mapping_family", "1"]
    if encoder == "opus" or (codec == "flac" and bits == 32):
        # Native Opus and FLAC 32 are experimental in the respective encoders.
        command += ["-strict", "-2"]
    if options.bitrate and not spec.lossless:
        command += ["-b:a", options.bitrate]
    elif options.bitrate:
        raise contracts.UsageError("bitrate applies only to lossy codecs")
    command += ["-ar", str(rate)]
    if layout_api:
        command += ["-ch_layout", target_layout]
    # Before that API, `-channel_layout` also sets the channel count, and the
    # count makes ffmpeg remix to its default layout for it (quad to 4.0)
    # while the file is still labelled as asked. The filter chain already
    # ends in the target layout, which the encoder then takes as it is.
    if sample_format is not None:
        command += ["-sample_fmt", _encoder_sample_format(encoder, sample_format)]
    if bits is not None and sample_format != "flt":
        command += ["-bits_per_raw_sample", str(bits)]
    if codec == "wav":
        command += ["-rf64", "auto"]
    for name, value in options.tags:
        command += ["-metadata", "%s=%s" % (name, value)]
    # Bit-exact mode fixes swresample's dither seed, so the independent decode
    # reference can require byte equality instead of hiding dither behind a
    # tolerance. It does not disable dither or change the sample rate.
    command += ["-flags:a", "+bitexact"]
    # The suffix stays: reading the file back may go by it.
    part = output.with_name(".afd-%d.part%s" % (os.getpid(), output.suffix))
    command += ["-f", spec.muxer, "-y", str(part)]
    try:
        result = _run(command)
    except BaseException:
        _discard(part)
        raise
    if result.returncode:
        _discard(part)
        message = _tail(result.stderr)
        if "channel layout" in message.lower() or "channel count" in message.lower():
            alternatives = _alternatives(ffmpeg, target_layout, len(target_channels), codec)
            suffix = "; lossless codecs that can hold it: %s" % ", ".join(alternatives) if alternatives else ""
            raise contracts.UsageError("codec %r rejected layout %r%s: %s" % (
                codec, target_layout, suffix, message))
        raise contracts.CaptureFailed("ffmpeg could not encode %s: %s" % (output, message))

    try:
        actual, samples = _verify(
            ffmpeg, part, spec, codec, encoder, info, start, end,
            target_channels, rate, bits, sample_format, filter_chain, messages,
        )
        lost = _lost_tags(part, options.tags)
        if lost:
            messages.append("a %s file does not hold the tag%s %s" % (
                output.suffix, "" if len(lost) == 1 else "s", ", ".join(lost)))
        os.replace(str(part), str(output))
    except BaseException:
        # A file that failed its check must not be mistaken for a capture.
        _discard(part)
        raise
    for message in messages:
        warnings.warn("%s: %s" % (output, message), RuntimeWarning)
    return EncodeResult(
        codec, encoder, spec.muxer, actual.layout, actual.rate, bits, samples,
        samples / float(actual.rate), end - start, info.rate, tuple(messages),
        tuple(notes),
    )


def _lost_tags(path: Path, tags: Sequence[Tuple[str, str]]) -> List[str]:
    """Names of the tags the container did not keep: some hold only a fixed set."""
    if not tags:
        return []
    result = _run((contracts.tool("ffprobe"), "-v", "error", "-show_entries",
                   "format_tags:stream_tags", "-of", "json", "-i", str(path)))
    if result.returncode:
        raise contracts.CaptureFailed("cannot read back the tags of %s: %s" % (path, _tail(result.stderr)))
    document = json.loads(result.stdout.decode("utf-8", "replace"))
    stored = {}  # type: Dict[str, str]
    for part in [document.get("format", {})] + document.get("streams", []):
        stored.update((name.lower(), value) for name, value in part.get("tags", {}).items())
    return [name for name, value in tags if stored.get(name) != value]


def _discard(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _verify(ffmpeg: str, output: Path, spec: CodecSpec, codec: str,
            encoder: str, info: StreamInfo, start: int, end: int,
            target_channels: Tuple[str, ...], rate: int, bits: Optional[int],
            sample_format: Optional[str], filter_chain: str,
            messages: List[str]) -> Tuple[StreamInfo, int]:
    """Read the encoded file back: what it declares and how many samples it holds.

    Lossless files are compared sample for sample with the cut they were made
    from. Appends to `messages` what the reader should be warned about.
    """
    target_layout = formats.layout_name(target_channels)
    # What was just written is known, so reading it back does not depend on
    # ffmpeg guessing the format of a headerless stream.
    demuxer = spec.muxer if spec.muxer in _HEADERLESS else None
    try:
        actual = probe(output, demuxer)
    except contracts.TargetNotFound as exc:
        raise contracts.CaptureFailed("cannot read back the encoded file: %s" % exc) from exc
    if demuxer is not None:
        try:
            guessed = probe(output)
            recognised = (guessed.channels, guessed.rate) == (actual.channels, actual.rate)
        except contracts.AfdError:
            recognised = False
        if not recognised:
            # A single frame of raw (E-)AC-3 can be too little for detection
            # by content, which is all a headerless file offers.
            messages.append(
                "the %s file is too short (%d samples) to be recognised without "
                "naming its format; ffmpeg reads it with -f %s"
                % (codec, end - start, demuxer)
            )
    if spec.lossless and actual.bits != bits:
        raise contracts.UsageError(
            "ffmpeg encoder %r stored %d bits instead of the requested %d; "
            "this build cannot preserve that depth (use wav or wavpack)"
            % (encoder, actual.bits, bits or -1)
        )
    actual_channels = actual.channels
    if codec in ("ac3", "eac3") and any(name in ("BL", "BR") for name in target_channels):
        # AC-3 stores one surround pair without the WAV back/side distinction;
        # FFmpeg's decoder labels it side even when the input mask said back.
        actual_channels = tuple(
            {"SL": "BL", "SR": "BR"}.get(name, name) for name in actual_channels
        )
    if actual_channels != target_channels:
        raise contracts.CaptureFailed(
            "encoded layout verification failed: wanted %s, decoded %s"
            % (target_layout, actual.layout)
        )
    if actual.rate != rate:
        raise contracts.CaptureFailed(
            "encoded rate verification failed: wanted %d, decoded %d" % (rate, actual.rate)
        )
    if spec.lossless:
        raw_format = ("f32le" if sample_format == "flt" else
                      {16: "s16le", 24: "s24le", 32: "s32le"}[bits or 32])
        samples = _verify_lossless(ffmpeg, info, output, filter_chain, raw_format,
                                   len(target_channels))
        expected = end - start
        if rate != info.rate:
            expected = int(round(expected * rate / float(info.rate)))
        if samples != expected:
            raise contracts.CaptureFailed(
                "lossless duration verification failed: wanted %d samples, decoded %d"
                % (expected, samples)
            )
    else:
        samples = _count_decoded(ffmpeg, output, len(target_channels), demuxer)
        expected = end - start
        if rate != info.rate:
            expected = int(round(expected * rate / float(info.rate)))
        # Raw AC-3/E-AC-3 have no edit list and must pad their final frame;
        # Opus/AAC can additionally carry encoder delay. A whole 100 ms or
        # four 1024-sample frames catches truncation without rejecting padding.
        if abs(samples - expected) > max(4096, rate // 10):
            raise contracts.CaptureFailed(
                "lossy duration verification failed: expected about %d samples, decoded %d"
                % (expected, samples)
            )
        if not samples:
            # ffmpeg 6.0 and older give back nothing at all from an AAC file
            # holding less than about a millisecond (measured: up to 25
            # samples at 48 kHz).
            raise contracts.CaptureFailed(
                "the %s file decodes to no audio: %d samples are too few for this ffmpeg "
                "to store in %s" % (codec, end - start, spec.muxer)
            )
    return actual, samples


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()
