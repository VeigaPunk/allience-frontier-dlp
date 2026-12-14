"""The CAF container of the capture master.

afd writes the CAF header itself and lets the recorder append raw PCM after it. The file is
therefore complete from its first byte on: the data chunk is declared open-ended ("until the
end of the file") while recording, so a master whose recorder was killed stays readable, and
the channel labels never depend on what a muxer chooses to write. FFmpeg's own CAF muxer
labels 5.1(back) as 5.1(side), declares 7.1 with rear and side swapped and cannot express a
custom channel order.

CAF holds little-endian integer and float PCM as captured, has a 64-bit data size and names
every channel, in any order.
"""
from __future__ import annotations

import struct
from pathlib import Path
from typing import Sequence, Tuple

from afd.formats import SAMPLE_FORMATS

# CoreAudio channel labels. The first eighteen are also, in this order, the bits of the
# channel bitmap, which equal the WAVE mask bits FFmpeg uses.
_LABELS = {
    "FL": 1, "FR": 2, "FC": 3, "LFE": 4, "BL": 5, "BR": 6,
    "FLC": 7, "FRC": 8, "BC": 9, "SL": 10, "SR": 11, "TC": 12,
    "TFL": 13, "TFC": 14, "TFR": 15, "TBL": 16, "TBC": 17, "TBR": 18,
}
_FLAG_FLOAT = 1
_FLAG_LITTLE_ENDIAN = 2
_USE_CHANNEL_BITMAP = 0x10000
_OPEN_ENDED = -1
_FILE_HEADER = b"caff" + struct.pack(">HH", 1, 0)


def native_order(channels: Sequence[str]) -> Tuple[str, ...]:
    """The same channels in FFmpeg's native order. ValueError on a name CAF cannot label."""
    try:
        return tuple(sorted(channels, key=_LABELS.__getitem__))
    except KeyError as exc:
        raise ValueError("unknown channel: %s" % exc.args[0])


def master_codec(sample_format: str) -> str:
    """FFmpeg PCM codec whose raw bytes are the CAF payload for a pulse sample format.

    CAF has no unsigned 8-bit PCM; u8 is stored as s8, a reversible offset of 128.
    """
    if sample_format == "u8":
        return "pcm_s8"
    return SAMPLE_FORMATS[sample_format].codec


def sample_bytes(sample_format: str) -> int:
    """Bytes one sample of a pulse sample format occupies in the master."""
    return {"pcm_s8": 1, "pcm_s16le": 2, "pcm_s24le": 3, "pcm_s32le": 4, "pcm_f32le": 4}[
        master_codec(sample_format)
    ]


def _chunk(name: bytes, payload: bytes) -> bytes:
    return name + struct.pack(">q", len(payload)) + payload


def _channel_layout(channels: Sequence[str]) -> bytes:
    labels = [_LABELS[name] for name in channels]
    if labels == sorted(labels):
        # A bitmap implies ascending label order; every reader understands it.
        bitmap = 0
        for label in labels:
            bitmap |= 1 << (label - 1)
        return struct.pack(">III", _USE_CHANNEL_BITMAP, bitmap, 0)
    descriptions = b"".join(struct.pack(">II12x", label, 0) for label in labels)
    return struct.pack(">III", 0, 0, len(labels)) + descriptions


def header(sample_format: str, rate: int, channels: Sequence[str]) -> bytes:
    """Everything that precedes the first sample of a master with these properties."""
    width = sample_bytes(sample_format)
    flags = _FLAG_LITTLE_ENDIAN | (_FLAG_FLOAT if master_codec(sample_format) == "pcm_f32le" else 0)
    count = len(channels)
    description = struct.pack(
        ">d4sIIIII", float(rate), b"lpcm", flags, count * width, 1, count, 8 * width
    )
    return b"".join((
        _FILE_HEADER,
        _chunk(b"desc", description),
        _chunk(b"chan", _channel_layout(channels)),
        # The data chunk starts with a 32-bit edit count; the samples follow it.
        b"data", struct.pack(">q", _OPEN_ENDED), struct.pack(">I", 0),
    ))


def _data_chunk(file) -> Tuple[int, int]:
    """(offset of the data chunk's size field, offset of its payload)."""
    file.seek(0)
    if file.read(len(_FILE_HEADER)) != _FILE_HEADER:
        raise ValueError("not a CAF file")
    offset = len(_FILE_HEADER)
    while True:
        file.seek(offset)
        head = file.read(12)
        if len(head) < 12:
            raise ValueError("CAF file without a data chunk")
        name, size = struct.unpack(">4sq", head)
        if name == b"data":
            return offset + 4, offset + 12
        if size < 0:
            raise ValueError("open-ended CAF chunk before the data chunk")
        offset += 12 + size


def finalize(path: Path) -> int:
    """Record the final size of the data chunk; returns the number of whole frames stored.

    A partial frame left at the end by an interrupted writer is cut off, so the declared size
    always is a whole number of frames.
    """
    with path.open("r+b") as file:
        size_offset, payload_offset = _data_chunk(file)
        file.seek(8 + 12 + 8 + 4 + 4)
        frame_bytes = struct.unpack(">I", file.read(4))[0]
        end = file.seek(0, 2)
        samples_offset = payload_offset + 4
        frames = max(0, end - samples_offset) // frame_bytes if frame_bytes else 0
        file.truncate(samples_offset + frames * frame_bytes)
        file.seek(size_offset)
        file.write(struct.pack(">q", 4 + frames * frame_bytes))
    return frames
