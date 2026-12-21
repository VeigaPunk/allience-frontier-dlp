"""Reading a capture master as the plain PCM it holds.

ffmpeg's CAF demuxer handles an 8-channel float master in packets of 128 frames at several
times the cost of its raw PCM demuxer, and post-processing reads a master five times. Behind
its header a master is nothing but interleaved samples, so ffmpeg is told their format and
where they start instead. Every other file, and any CAF that is not exactly that, is left to
ffmpeg's own detection.
"""
from __future__ import annotations

import functools
import struct
import subprocess
from pathlib import Path
from typing import Optional, Tuple

_FLOAT = 1
_LITTLE_ENDIAN = 2
# (flags, bits per sample) -> ffmpeg raw format
_FORMATS = {
    (_LITTLE_ENDIAN, 8): "s8",
    (_LITTLE_ENDIAN, 16): "s16le",
    (_LITTLE_ENDIAN, 24): "s24le",
    (_LITTLE_ENDIAN, 32): "s32le",
    (_LITTLE_ENDIAN | _FLOAT, 32): "f32le",
}


@functools.lru_cache(maxsize=8)
def has_layout_api(ffmpeg: str) -> bool:
    """Whether this ffmpeg has the channel-layout API of 5.1 (`-ch_layout`, `ochl`)."""
    try:
        listing = subprocess.run(
            [ffmpeg, "-hide_banner", "-h", "full"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return False
    return b"-ch_layout" in listing.stdout


def raw_input_options(ffmpeg: str, path: Path, rate: int, channels: int, layout: str) -> Tuple[str, ...]:
    """ffmpeg input options that read `path` as raw PCM; empty when it has to be demuxed."""
    found = _caf_samples(path, rate, channels)
    # Older versions cannot be told the layout of raw samples.
    if found is None or not has_layout_api(ffmpeg):
        return ()
    raw_format, offset = found
    return ("-f", raw_format, "-ar", str(rate), "-ch_layout", layout,
            "-skip_initial_bytes", str(offset))


def _caf_samples(path: Path, rate: int, channels: int) -> Optional[Tuple[str, int]]:
    """(raw format, offset of the first sample) of a CAF file that ends in its samples."""
    try:
        with path.open("rb") as file:
            if file.read(8) != b"caff\0\1\0\0":
                return None
            raw_format = None  # type: Optional[str]
            frame_bytes = 0
            while True:
                head = file.read(12)
                if len(head) < 12:
                    return None
                name, size = struct.unpack(">4sq", head)
                if name == b"data":
                    break
                if size < 0:
                    return None
                if name != b"desc":
                    file.seek(size, 1)
                    continue
                if size != 32:
                    return None
                declared_rate, codec, flags, frame_bytes, frames, count, bits = struct.unpack(
                    ">d4sIIIII", file.read(32))
                if (codec, declared_rate, count, frames, frame_bytes) != (
                        b"lpcm", rate, channels, 1, channels * bits // 8):
                    return None
                raw_format = _FORMATS.get((flags, bits))
            # The samples follow a 32-bit edit count.
            start = file.tell() + 4
            end = file.seek(0, 2)
    except (OSError, struct.error):
        return None
    if raw_format is None or size not in (-1, end - start + 4) or (end - start) % frame_bytes:
        return None
    return raw_format, start
