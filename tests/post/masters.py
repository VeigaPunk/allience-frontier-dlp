"""Masters shaped like the ones the recorder writes, for the afd.post tests.

A capture master is a CAF file: a header naming every channel, then raw PCM.
ffmpeg reads such a file in packets of at most 4096 bytes, so an 8-channel
float capture arrives 128 frames at a time and a 5.1 16-bit one 341 frames at
a time, where a WAV made by ffmpeg arrives in 4096-frame packets. Code that
only ever met the WAV kind has not met a real capture.

The header is written here, not by ffmpeg's CAF muxer, which declares 7.1 with
rear and side swapped.
"""
from __future__ import annotations

import array
import struct
import subprocess
import sys

from afd import contracts, formats

# CoreAudio channel bitmap bits, which are the WAVE mask bits.
_BITS = {"FL": 0, "FR": 1, "FC": 2, "LFE": 3, "BL": 4, "BR": 5,
         "FLC": 6, "FRC": 7, "BC": 8, "SL": 9, "SR": 10}
_WIDTH = {"f32le": 4, "s16le": 2, "s24le": 3}
_TYPECODE = {"f32le": "f", "s16le": "h", "s32le": "i"}

# Largest packet ffmpeg's CAF demuxer hands on.
CAF_PACKET_BYTES = 4096
TWIN_PACKET_FRAMES = 12000


def packet_frames(layout, sample_format):
    """Frames per packet ffmpeg reads from a CAF master of this shape."""
    return CAF_PACKET_BYTES // (len(formats.layout_channels(layout)) * _WIDTH[sample_format])


def _ffmpeg(arguments, capture=False):
    result = subprocess.run(
        [contracts.tool("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error"]
        + list(arguments),
        stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL, check=False,
    )
    if result.returncode:
        raise AssertionError(
            "ffmpeg failed: %s\n%s"
            % (" ".join(arguments), result.stderr.decode("utf-8", "replace").strip())
        )
    return result.stdout


def synthesize(expressions, layout, rate, frames, sample_format):
    """Raw interleaved PCM of one aevalsrc expression per channel."""
    if len(expressions) != len(formats.layout_channels(layout)):
        raise AssertionError("%s needs one expression per channel" % layout)
    return _ffmpeg([
        "-f", "lavfi",
        "-i", "aevalsrc=exprs=%s:s=%d:channel_layout=%s" % ("|".join(expressions), rate, layout),
        "-af", "atrim=end_sample=%d" % frames,
        "-f", sample_format, "-c:a", "pcm_" + sample_format, "pipe:1",
    ], capture=True)


def write_caf(path, pcm, layout, rate, sample_format):
    """CAF file holding `pcm` (raw, little-endian, channels in ffmpeg's native order)."""
    channels = formats.layout_channels(layout)
    bits = [_BITS[name] for name in channels]
    if bits != sorted(bits):
        raise AssertionError("a channel bitmap cannot describe the order of %s" % layout)
    width = _WIDTH[sample_format]
    flags = 2 | (1 if sample_format == "f32le" else 0)   # little-endian, float

    def chunk(name, payload):
        return name + struct.pack(">q", len(payload)) + payload

    description = struct.pack(
        ">d4sIIIII", float(rate), b"lpcm", flags, len(channels) * width, 1,
        len(channels), 8 * width,
    )
    bitmap = sum(1 << bit for bit in bits)
    with open(str(path), "wb") as stream:
        stream.write(b"caff" + struct.pack(">HH", 1, 0))
        stream.write(chunk(b"desc", description))
        stream.write(chunk(b"chan", struct.pack(">III", 0x10000, bitmap, 0)))
        # The data chunk starts with a 32-bit edit count.
        stream.write(chunk(b"data", struct.pack(">I", 0) + pcm))
    return path


def write_twin(path, master, sample_format):
    """The samples of `master` in a file ffmpeg reads in large packets.

    WavPack keeps integer and float samples exactly and is read one block at
    a time with every ffmpeg, where the packets of a WAV depend on the version.
    """
    _ffmpeg([
        "-i", str(master), "-c:a", "wavpack", "-frame_size", str(TWIN_PACKET_FRAMES),
        "-sample_fmt", "fltp" if sample_format == "f32le" else "s16p",
        "-f", "wv", "-y", str(path),
    ])
    return path


def decode(path, sample_format, demuxer=None):
    """Interleaved samples of the first audio stream as an array."""
    arguments = ["-f", demuxer] if demuxer else []
    data = _ffmpeg(arguments + [
        "-i", str(path), "-map", "0:a:0",
        "-f", sample_format, "-c:a", "pcm_" + sample_format, "pipe:1",
    ], capture=True)
    values = array.array(_TYPECODE[sample_format])
    values.frombytes(data)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def packets(path):
    """Duration in samples of every packet in the first audio stream."""
    result = subprocess.run(
        [contracts.tool("ffprobe"), "-v", "error", "-select_streams", "a:0",
         "-show_entries", "packet=duration", "-of", "csv=p=0", str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True,
    )
    return [int(line.strip(",")) for line in result.stdout.decode("ascii").split()]
