"""A capture master read as raw PCM gives what demuxing it gives; anything else is demuxed."""
from __future__ import annotations

import random
import shutil
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from afd import contracts
from afd.capture import _caf
from afd.formats import SAMPLE_FORMATS, layout_channels
from afd.post import pcm, scan
from tests.scratch import scratch_root

SCRATCH = scratch_root("post-pcm")
FFMPEG = contracts.tool("ffmpeg")
HAVE_TOOLS = bool(shutil.which(FFMPEG) and shutil.which(contracts.tool("ffprobe")))
RATE = 48000


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class RawInputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="pcm-", dir=str(SCRATCH)))
        self.addCleanup(shutil.rmtree, str(self.root), True)

    def master(self, sample_format="float32le", layout="5.1", frames=5000, finalize=True):
        channels = layout_channels(layout)
        source = random.Random(7)
        count = frames * len(channels)
        if sample_format == "float32le":
            samples = struct.pack("<%df" % count, *(source.uniform(-0.9, 0.9) for _ in range(count)))
        else:
            samples = bytes(source.getrandbits(8) for _ in range(count * _caf.sample_bytes(sample_format)))
        path = self.root / ("%s-%s.caf" % (sample_format, layout))
        path.write_bytes(_caf.header(sample_format, RATE, channels) + samples)
        if finalize:
            _caf.finalize(path)
        return path

    def decoded(self, info):
        chunks = []
        scan._run([FFMPEG, "-v", "error", *info.input, "-f", "f64le", "-c:a", "pcm_f64le", "pipe:1"],
                  consume=chunks.append)
        return b"".join(chunks)

    def test_every_master_format_reads_the_same_as_through_the_demuxer(self):
        if not pcm.has_layout_api(FFMPEG):
            self.skipTest("this ffmpeg cannot be told the layout of raw samples")
        for sample_format in SAMPLE_FORMATS:
            for layout in ("mono", "5.1", "7.1", "FL+FR+LFE+BC"):
                if sample_format == "s24-32le":
                    continue                    # recorded as s32le
                with self.subTest(format=sample_format, layout=layout):
                    raw = scan.probe(self.master(sample_format, layout))
                    self.assertTrue(raw.input_options)
                    with mock.patch.object(scan, "raw_input_options", return_value=()):
                        demuxed = scan.probe(raw.path)
                    self.assertEqual(self.decoded(raw), self.decoded(demuxed))
                    self.assertEqual(scan.scan(raw.path).analysis.layout, layout)

    def options(self, path, rate=RATE, channels=6):
        return pcm.raw_input_options(FFMPEG, path, rate, channels, "5.1")

    def test_only_a_plain_whole_master_is_read_raw(self):
        if not pcm.has_layout_api(FFMPEG):
            self.skipTest("this ffmpeg cannot be told the layout of raw samples")
        self.assertTrue(self.options(self.master(finalize=False)), "a master of a killed recorder")
        path = self.master()
        self.assertTrue(self.options(path))
        self.assertEqual(self.options(path, rate=44100), ())
        self.assertEqual(self.options(path, channels=8), ())
        whole = path.read_bytes()
        for name, data in (
            ("samples followed by another chunk", whole + b"free" + struct.pack(">q", 0)),
            ("partial frame", whole[:-3]),
            ("cut inside the header", whole[:40]),
            ("not a CAF file", b"RIFF" + whole[4:]),
        ):
            with self.subTest(name):
                path.write_bytes(data)
                self.assertEqual(self.options(path), ())

    def test_an_ffmpeg_without_the_layout_api_demuxes(self):
        with mock.patch.object(pcm, "has_layout_api", return_value=False):
            self.assertEqual(self.options(self.master()), ())


if __name__ == "__main__":
    unittest.main()
