"""Every codec against masters shaped like a real capture.

The recorder's master is a CAF that ffmpeg reads in small packets (128 frames
for 7.1 float), and a sample-accurate cut starts in the middle of one. The
encoder therefore first sees a frame of some arbitrary short length, and the
last one is arbitrary too. These tests pin what must not depend on either:
that every codec encodes at all, that no program sample moves or goes
missing, and that the file is the same whatever container held the samples.
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import tempfile
import unittest
import warnings
from pathlib import Path

from afd import contracts, formats
from afd.post import process
from tests.post import masters
from tests.scratch import scratch_root

SCRATCH = scratch_root("post-master-tests")
FFMPEG = contracts.tool("ffmpeg")
FFPROBE = contracts.tool("ffprobe")
HAVE_TOOLS = shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None

RATE = 48000
FRAMES = 40000
# Not multiples of a packet (128, 170, 256 or 341 frames) or of any encoder
# frame, and more than the default 0.2 s of silence away from either end.
START, END = 12001, 30002
SHORT_START = 7841
SUFFIX = {"flac": ".flac", "wav": ".wav", "wavpack": ".wv", "alac": ".m4a",
          "opus": ".opus", "aac": ".m4a", "ac3": ".ac3", "eac3": ".eac3"}
LOSSLESS = ("flac", "wav", "wavpack", "alac")
LOSSY = ("opus", "aac", "ac3", "eac3")
# The widest layout each codec holds, of the two the recorder produces most.
LAYOUT = {"flac": "7.1", "wav": "7.1", "wavpack": "7.1", "opus": "7.1", "aac": "7.1",
          "alac": "5.1", "ac3": "5.1", "eac3": "5.1"}
# Samples a lossy decoder may append: codec frames, and the delay of a
# resampler-free pipeline is zero.
LOSSY_PADDING = 2 * 1536
FREQUENCY = {"FL": 396, "FR": 468, "FC": 564, "LFE": 56, "BL": 652, "BR": 764,
             "SL": 876, "SR": 988}
# ffmpeg's (E-)AC-3 encoder delays the signal by 256 samples and a raw stream
# has no edit list to take them off again; Opus and AAC files carry theirs.
DELAY = {"ac3": 256, "eac3": 256}


def _tone(name, start, end):
    """Tone on a pedestal: every sample of the gate is above the threshold."""
    return "(0.2+0.1*sin(2*PI*%d*t))*gte(n\\,%d)*lt(n\\,%d)" % (FREQUENCY[name], start, end)


def _encoders():
    listing = subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"], stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=True,
    ).stdout.decode("utf-8", "replace")
    return {line.split()[1] for line in listing.splitlines() if len(line.split()) > 1}


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class CaptureShapedMasterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="masters-", dir=str(SCRATCH)))
        cls.addClassCleanup(shutil.rmtree, str(cls.root), ignore_errors=True)
        available = _encoders()
        cls.missing = {
            codec for codec, names in (
                ("flac", ("flac",)), ("wavpack", ("wavpack",)), ("alac", ("alac",)),
                ("opus", ("libopus",)), ("aac", ("aac",)), ("ac3", ("ac3",)),
                ("eac3", ("eac3",)),
            ) if not available.intersection(names)
        }
        cls.masters = {}
        cls.pcm = {}
        for layout in ("7.1", "5.1"):
            for sample_format in ("s16le", "f32le"):
                key = (layout, sample_format)
                channels = formats.layout_channels(layout)
                pcm = masters.synthesize(
                    [_tone(name, START, END) for name in channels],
                    layout, RATE, FRAMES, sample_format,
                )
                name = "program-%s-%s" % (len(channels), sample_format)
                caf = masters.write_caf(cls.root / (name + ".caf"), pcm, layout, RATE,
                                        sample_format)
                cls.masters[key] = caf
                cls.pcm[key] = masters.decode(caf, sample_format)

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="case-", dir=str(self.root)))
        self.addCleanup(shutil.rmtree, str(self.work), ignore_errors=True)

    def need(self, codec):
        if codec in self.missing:
            self.skipTest("this ffmpeg has no %s encoder" % codec)

    def run_process(self, master, codec, **options):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            [output] = process(
                master, self.work / ("%s-%s%s" % (master.stem, codec, SUFFIX[codec])),
                contracts.PostOptions(codec=codec, **options), {},
            )
        with Path(output.manifest_path).open("r", encoding="utf-8") as stream:
            return output, json.load(stream)

    def test_masters_arrive_in_small_packets_and_keep_their_layout(self):
        """The fixture is what it claims to be, or the tests below prove nothing."""
        for (layout, sample_format), path in self.masters.items():
            with self.subTest(layout=layout, sample_format=sample_format):
                sizes = masters.packets(path)
                expected = masters.packet_frames(layout, sample_format)
                self.assertLess(expected, 400)
                self.assertEqual(set(sizes[:-1]), {expected})
                self.assertNotEqual(START % expected, 0)
        samples = self.pcm[("7.1", "s16le")]
        order = formats.layout_channels("7.1")
        for index, name in enumerate(order):
            channel = samples[index::8][START:END]
            step = 2.0 * math.pi * FREQUENCY[name] / RATE
            sine = sum(value * math.sin(step * (START + position))
                       for position, value in enumerate(channel))
            self.assertAlmostEqual(2.0 * sine / len(channel) / 32768.0, 0.1, delta=0.01,
                                   msg="%s does not carry its own tone" % name)

    def test_lossless_codecs_keep_every_sample_of_a_cut_inside_a_packet(self):
        for codec in LOSSLESS:
            for pad_s in (0.0, 0.05):
                with self.subTest(codec=codec, pad_s=pad_s):
                    self.need(codec)
                    layout = LAYOUT[codec]
                    count = len(formats.layout_channels(layout))
                    master = self.masters[(layout, "s16le")]
                    output, manifest = self.run_process(master, codec, pad_s=pad_s, bits=16)
                    trim = manifest["trim"]
                    self.assertEqual(
                        (trim["program_start_sample"], trim["program_end_sample"]),
                        (START, END))
                    self.assertEqual(trim["start_sample"], START - round(pad_s * RATE))
                    self.assertGreaterEqual(trim["end_sample"], END + round(pad_s * RATE))
                    self.assertEqual(output.layout, layout)
                    expected = self.pcm[(layout, "s16le")][
                        trim["start_sample"] * count:trim["end_sample"] * count]
                    self.assertEqual(masters.decode(output.path, "s16le"), expected)

    def test_float_capture_survives_untouched_in_wav_and_wavpack(self):
        for codec in ("wav", "wavpack"):
            with self.subTest(codec=codec):
                self.need(codec)
                master = self.masters[("7.1", "f32le")]
                output, manifest = self.run_process(master, codec, pad_s=0.0)
                self.assertEqual(output.bits, 32)
                self.assertEqual(manifest["trim"]["start_sample"], START)
                expected = self.pcm[("7.1", "f32le")][START * 8:END * 8]
                self.assertEqual(masters.decode(output.path, "f32le"), expected)

    def test_lossy_codecs_keep_the_program_where_it_was(self):
        """A short first frame that was dropped or duplicated shifts the tones."""
        for codec in LOSSY:
            with self.subTest(codec=codec):
                self.need(codec)
                layout = LAYOUT[codec]
                channels = formats.layout_channels(layout)
                count = len(channels)
                master = self.masters[(layout, "f32le")]
                output, manifest = self.run_process(master, codec, pad_s=0.0)
                self.assertEqual(manifest["trim"]["start_sample"], START)
                demuxer = codec if codec in ("ac3", "eac3") else None
                decoded = masters.decode(output.path, "f32le", demuxer)
                frames = len(decoded) // count
                self.assertGreaterEqual(frames, END - START)
                self.assertLessEqual(frames, END - START + LOSSY_PADDING)
                # Away from the edges. Each channel's tone is projected on the
                # master's own sine and cosine: coding noise averages out, a
                # shift shows as phase (one sample is 7 degrees at 988 Hz).
                span = range(2000, END - START - 2000)
                delay = DELAY.get(codec, 0)
                for index, name in enumerate(channels):
                    if name == "LFE":
                        continue
                    step = 2.0 * math.pi * FREQUENCY[name] / RATE
                    along = across = 0.0
                    for position in span:
                        value = decoded[position * count + index]
                        angle = step * (START + position - delay)
                        along += value * math.sin(angle)
                        across += value * math.cos(angle)
                    amplitude = 2.0 * math.hypot(along, across) / len(span)
                    phase = math.degrees(math.atan2(across, along))
                    self.assertAlmostEqual(amplitude, 0.1, delta=0.02, msg=name)
                    self.assertLess(abs(phase), 3.0,
                                    "%s is %.1f degrees away from the master" % (name, phase))

    def test_output_does_not_depend_on_the_container_of_the_master(self):
        """The same samples from two containers reach the cut in packets of a
        few hundred and of 12000 frames, so the first frame after it differs."""
        for codec in LOSSLESS + LOSSY:
            for sample_format in ("f32le", "s16le"):
                with self.subTest(codec=codec, sample_format=sample_format):
                    self.need(codec)
                    layout = LAYOUT[codec]
                    caf = self.masters[(layout, sample_format)]
                    twin = masters.write_twin(
                        self.work / (caf.stem + "-twin.wv"), caf, sample_format)
                    self.assertEqual(masters.decode(twin, sample_format),
                                     self.pcm[(layout, sample_format)])
                    self.assertEqual(masters.packets(twin)[0], masters.TWIN_PACKET_FRAMES)
                    first, _ = self.run_process(caf, codec, pad_s=0.0)
                    second, _ = self.run_process(twin, codec, pad_s=0.0)
                    demuxer = codec if codec in ("ac3", "eac3") else None
                    self.assertEqual(masters.decode(first.path, "f32le", demuxer),
                                     masters.decode(second.path, "f32le", demuxer))
                    if codec != "opus":
                        # Ogg gives every stream a random serial number.
                        self.assertEqual(Path(first.path).read_bytes(),
                                         Path(second.path).read_bytes())

    def test_dither_does_not_depend_on_the_container_of_the_master(self):
        """swresample restarts its dither noise at points that depend on the
        frames it is handed; past 2.7 s the same float samples from two
        containers came out as different 24-bit samples."""
        self.need("flac")
        frames, start, end = 150000, 12001, 149000
        pcm = masters.synthesize(
            [_tone(name, start, end) for name in formats.layout_channels("7.1")],
            "7.1", RATE, frames, "f32le",
        )
        caf = masters.write_caf(self.work / "long.caf", pcm, "7.1", RATE, "f32le")
        twin = masters.write_twin(self.work / "long-twin.wv", caf, "f32le")
        first, manifest = self.run_process(caf, "flac", pad_s=0.0, min_silence_s=0.01)
        second, _ = self.run_process(twin, "flac", pad_s=0.0, min_silence_s=0.01)
        self.assertEqual(first.bits, 24)
        self.assertEqual(
            (manifest["trim"]["start_sample"], manifest["trim"]["end_sample"]), (start, end))
        self.assertEqual(Path(first.path).read_bytes(), Path(second.path).read_bytes())

    def test_flac_and_wavpack_blocks_are_the_encoders_own_size(self):
        """Blocks the size of the first frame after the cut (under 128 samples
        here) double a WavPack file and bloat a FLAC one."""
        for codec, block in (("flac", 4608), ("wavpack", 12000)):
            with self.subTest(codec=codec):
                self.need(codec)
                output, _ = self.run_process(
                    self.masters[("7.1", "f32le")], codec, pad_s=0.0)
                sizes = masters.packets(output.path)
                self.assertEqual(sum(sizes), END - START)
                self.assertEqual(set(sizes[:-1]), {block})
                self.assertLessEqual(sizes[-1], block)

    def test_program_shorter_than_any_encoder_frame(self):
        """One sample, 127 and 1159: below every packet and every codec frame.

        The last makes a single AC-3 frame that ffmpeg does not recognise as
        AC-3 unless it is told; the file is still verified, and says so.
        """
        for length in (1, 127, 1159):
            pcm = {}
            caf = {}
            for layout in ("7.1", "5.1"):
                channels = formats.layout_channels(layout)
                data = masters.synthesize(
                    [_tone(name, SHORT_START, SHORT_START + length) for name in channels],
                    layout, RATE, 12000, "s16le",
                )
                caf[layout] = masters.write_caf(
                    self.work / ("short-%d-%d.caf" % (length, len(channels))),
                    data, layout, RATE, "s16le")
                pcm[layout] = masters.decode(caf[layout], "s16le")
            for codec in LOSSLESS + LOSSY:
                with self.subTest(codec=codec, length=length):
                    self.need(codec)
                    layout = LAYOUT[codec]
                    count = len(formats.layout_channels(layout))
                    lossless = codec in LOSSLESS
                    try:
                        output, manifest = self.run_process(
                            caf[layout], codec, pad_s=0.0, min_silence_s=0.001,
                            bits=16 if lossless else None)
                    except contracts.CaptureFailed as exc:
                        # Older ffmpeg cannot store so little in an MP4 track.
                        # Refusing is right; an empty file would not be.
                        self.assertEqual((codec, length), ("aac", 1), str(exc))
                        self.assertIn("no audio", str(exc))
                        self.assertEqual(list(self.work.glob("*-aac.m4a*")), [])
                        continue
                    trim = manifest["trim"]
                    self.assertEqual(
                        (trim["program_start_sample"], trim["program_end_sample"]),
                        (SHORT_START, SHORT_START + length))
                    self.assertLessEqual(trim["start_sample"], SHORT_START)
                    self.assertGreaterEqual(trim["end_sample"], SHORT_START + length)
                    demuxer = codec if codec in ("ac3", "eac3") else None
                    if lossless:
                        self.assertEqual(
                            masters.decode(output.path, "s16le"),
                            pcm[layout][trim["start_sample"] * count:
                                        trim["end_sample"] * count])
                    else:
                        decoded = masters.decode(output.path, "f32le", demuxer)
                        self.assertGreaterEqual(len(decoded) // count, length)
                        self.assertEqual(manifest["output"]["samples"],
                                         len(decoded) // count)
                    if demuxer is not None:
                        recognised = subprocess.run(
                            [FFPROBE, "-v", "error", str(output.path)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        ).returncode == 0
                        told = [text for text in manifest["output"]["warnings"]
                                if "too short" in text and "-f " + codec in text]
                        self.assertEqual(len(told), 0 if recognised else 1,
                                         manifest["output"]["warnings"])


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class AlacFinalFrameTests(unittest.TestCase):
    """ffmpeg's ALAC encoder aborts on a multichannel file whose last frame is
    one or two samples long; one length in about two thousand is like that."""

    @classmethod
    def setUpClass(cls):
        if "alac" not in _encoders():
            raise unittest.SkipTest("this ffmpeg has no alac encoder")

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="alac-", dir=str(SCRATCH)))
        self.addCleanup(shutil.rmtree, str(self.work), ignore_errors=True)

    def master(self, name, frames, start, end):
        # Full-scale noise: nothing the encoder could save space on.
        pcm = masters.synthesize(
            ["(random(%d)*1.8-0.9)*gte(n\\,%d)*lt(n\\,%d)" % (index, start, end)
             for index in range(6)],
            "5.1", RATE, frames, "s16le",
        )
        path = masters.write_caf(self.work / name, pcm, "5.1", RATE, "s16le")
        return path, masters.decode(path, "s16le")

    def encode(self, master, **options):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            [output] = process(master, self.work / (master.stem + ".m4a"),
                               contracts.PostOptions(codec="alac", bits=16, **options), {})
        with Path(output.manifest_path).open("r", encoding="utf-8") as stream:
            manifest = json.load(stream)
        return output, manifest, [str(item.message) for item in caught]

    def test_cut_grows_by_a_few_samples_of_padding_when_the_master_has_them(self):
        for tail in (1, 2, 3, 7):
            with self.subTest(tail=tail):
                start, end = 3001, 3001 + 4096 + tail
                master, pcm = self.master("room-%d.caf" % tail, 12000, start, end)
                output, manifest, messages = self.encode(
                    master, pad_s=0.0, min_silence_s=0.001)
                trim = manifest["trim"]
                self.assertEqual(trim["start_sample"], start)
                self.assertEqual(trim["end_sample"], end + 8 - tail)
                self.assertEqual(trim["trailing_padding_samples"], 8 - tail)
                self.assertEqual(masters.decode(output.path, "s16le"),
                                 pcm[start * 6:trim["end_sample"] * 6])
                self.assertEqual(len(manifest["output"]["notes"]), 1)
                self.assertIn("%d more samples" % (8 - tail), manifest["output"]["notes"][0])
                self.assertEqual(manifest["output"]["warnings"], [])
                self.assertEqual(messages, [])

    def test_ordinary_lengths_are_cut_exactly(self):
        start, end = 3001, 3001 + 4096 + 8
        master, pcm = self.master("plain.caf", 12000, start, end)
        output, manifest, _ = self.encode(master, pad_s=0.0, min_silence_s=0.001)
        self.assertEqual(manifest["trim"]["end_sample"], end)
        self.assertEqual(manifest["output"]["notes"], [])
        self.assertEqual(masters.decode(output.path, "s16le"), pcm[start * 6:end * 6])

    def test_whole_file_of_an_awkward_length_is_still_written_complete(self):
        for frames in (4097, 8194):
            with self.subTest(frames=frames):
                master, pcm = self.master("whole-%d.caf" % frames, frames, 0, frames)
                output, manifest, messages = self.encode(master, trim=False)
                self.assertEqual(manifest["trim"]["start_sample"], 0)
                self.assertEqual(manifest["trim"]["end_sample"], frames)
                self.assertEqual(masters.decode(output.path, "s16le"), pcm)
                self.assertEqual(len(manifest["output"]["notes"]), 1)
                self.assertIn("uncompressed", manifest["output"]["notes"][0])
                self.assertEqual(messages, [])


if __name__ == "__main__":
    unittest.main()
