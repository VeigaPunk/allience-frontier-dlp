"""End-to-end codec and container tests for :func:`afd.post.process`.

Masters are synthesized with ffmpeg ``lavfi`` under the test scratch
directory (see ``tests/scratch.py``); the repository never stores media.
Every signal is a quarter second of one distinct sine per channel, so the
tests can detect channel permutation or a silent downmix from the decoded
samples alone. Lossless codecs are compared byte for byte against the decoded
master; lossy codecs are checked per channel with a coherent DFT projection.
"""
from __future__ import annotations

import array
import functools
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import warnings

from afd import contracts
from afd.post import process
from tests.scratch import scratch_root


RATE = 48000
DURATION_S = 0.25
FRAMES = int(RATE * DURATION_S)
SCRATCH_ROOT = scratch_root("post-codec-tests")
REPO_ROOT = Path(__file__).resolve().parents[2]

# FFmpeg native channel order is FL FR FC LFE BL BR SL SR and, for the wide
# variant, FL FR FC LFE BL BR FLC FRC. The frequencies are distinct, low enough
# to survive lossy coders, and chosen so no fundamental is a harmonic of
# another or of the LFE tone (the candidates stay several DFT bins apart).
FREQS_71 = (396, 468, 564, 56, 652, 764, 876, 988)
FREQS_71_WIDE = FREQS_71
FREQS_51 = FREQS_71[:6]

S32_SCALE = 2147483648.0
BIT_24_LSB = 2.0 ** -23

CODEC_SUFFIX = {
    "flac": ".flac",
    "wav": ".wav",
    "wavpack": ".wv",
    "alac": ".m4a",
    "aac": ".m4a",
    "opus": ".opus",
    "ac3": ".ac3",
    "eac3": ".eac3",
}


@functools.lru_cache(maxsize=None)
def _tone_basis(frequency):
    """Cosines and sines of one candidate frequency over FRAMES samples."""
    step = 2.0 * math.pi * frequency / RATE
    return (
        tuple(math.cos(step * index) for index in range(FRAMES)),
        tuple(math.sin(step * index) for index in range(FRAMES)),
    )


def _sine(amplitude, frequency):
    return "%.6g*sin(2*PI*%d*t)" % (amplitude, frequency)


def _as_array(raw, typecode):
    values = array.array(typecode)
    values.frombytes(raw[: len(raw) - len(raw) % values.itemsize])
    if sys.byteorder != "little":
        values.byteswap()
    return values


class CodecIntegrationTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        ffmpeg = shutil.which(contracts.tool("ffmpeg"))
        ffprobe = shutil.which(contracts.tool("ffprobe"))
        if not ffmpeg or not ffprobe:
            raise unittest.SkipTest(
                "ffmpeg and ffprobe are required for codec integration tests"
            )
        cls.ffmpeg = ffmpeg
        cls.ffprobe = ffprobe
        cls.tmpdir = Path(tempfile.mkdtemp(prefix="codec-cases-", dir=str(SCRATCH_ROOT)))
        cls.addClassCleanup(shutil.rmtree, cls.tmpdir, ignore_errors=True)
        cls.encoders = cls._list_encoders()

        cls.m71_24 = cls._make_master(
            "master-7.1-24.wav", "7.1", FREQS_71, (0.25,) * 8, "pcm_s24le"
        )
        cls.m71_32 = cls._make_master(
            "master-7.1-32.wav", "7.1", FREQS_71, (0.25,) * 8, "pcm_s32le"
        )
        cls.m71w_24 = cls._make_master(
            "master-7.1-wide-24.wav", "7.1(wide)", FREQS_71_WIDE,
            (0.25,) * 8, "pcm_s24le",
        )
        cls.m51_24 = cls._make_master(
            "master-5.1-24.wav", "5.1", FREQS_51, (0.25,) * 6, "pcm_s24le"
        )
        cls.f32_over = cls._make_master(
            "master-7.1-f32-over.wav", "7.1", FREQS_71,
            (0.9, 1.4, 0.2, 0.2, 0.2, 0.2, 0.2, 0.2), "pcm_f32le",
        )
        cls.f32_norm = cls._make_master(
            "master-7.1-f32-normal.wav", "7.1", FREQS_71,
            (0.5,) * 8, "pcm_f32le",
        )

        cls.m71_24_raw = cls._decode(cls.m71_24, "s32le")
        cls.m71_32_raw = cls._decode(cls.m71_32, "s32le")
        cls.m71w_24_raw = cls._decode(cls.m71w_24, "s32le")
        cls.m51_24_raw = cls._decode(cls.m51_24, "s32le")
        cls.f32_over_raw = cls._decode(cls.f32_over, "f32le")
        cls.f32_norm_raw = cls._decode(cls.f32_norm, "f32le")
        for raw, channels, label in (
            (cls.m71_24_raw, 8, "7.1 master"),
            (cls.m71_32_raw, 8, "7.1 32-bit master"),
            (cls.m71w_24_raw, 8, "7.1(wide) master"),
            (cls.m51_24_raw, 6, "5.1 master"),
            (cls.f32_over_raw, 8, "float 7.1 master"),
            (cls.f32_norm_raw, 8, "float 7.1 master"),
        ):
            frames = cls._frame_count(raw, channels, label)
            if frames != FRAMES:
                raise AssertionError(
                    "%s has %d frames, expected %d" % (label, frames, FRAMES)
                )

    # -- ffmpeg helpers -------------------------------------------------

    @classmethod
    def _run(cls, command):
        result = subprocess.run(
            list(command), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
        if result.returncode:
            raise AssertionError(
                "command failed (%d): %s\n%s"
                % (result.returncode, " ".join(command),
                   result.stderr.decode("utf-8", "replace").strip())
            )
        return result

    @classmethod
    def _make_master(cls, filename, layout, frequencies, amplitudes, sample_format):
        expressions = "|".join(
            _sine(amplitude, frequency)
            for amplitude, frequency in zip(amplitudes, frequencies)
        )
        source = "aevalsrc=exprs=%s:s=%d:d=%s:c=%s" % (
            expressions, RATE, DURATION_S, layout,
        )
        path = cls.tmpdir / filename
        cls._run([
            cls.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", source,
            "-c:a", sample_format, "-rf64", "auto", "-y", str(path),
        ])
        return path

    @classmethod
    def _decode(cls, path, raw_format):
        codec = {"s32le": "pcm_s32le", "f32le": "pcm_f32le"}[raw_format]
        result = cls._run([
            cls.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(path), "-map", "0:a:0", "-vn", "-sn", "-dn",
            "-c:a", codec, "-f", raw_format, "pipe:1",
        ])
        return result.stdout

    @classmethod
    def _probe(cls, path):
        result = cls._run([
            cls.ffprobe, "-v", "error", "-select_streams", "a:0",
            "-show_entries",
            "stream=channels,channel_layout,sample_rate,sample_fmt,"
            "bits_per_raw_sample",
            "-of", "json", str(path),
        ])
        document = json.loads(result.stdout.decode("utf-8"))
        return document["streams"][0]

    @classmethod
    def _list_encoders(cls):
        result = cls._run([cls.ffmpeg, "-hide_banner", "-encoders"])
        available = set()
        for line in result.stdout.decode("utf-8", "replace").splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0].startswith("A"):
                available.add(fields[1])
        return available

    @staticmethod
    def _frame_count(raw, channels, label):
        frame_bytes = channels * 4
        if len(raw) % frame_bytes:
            raise AssertionError(
                "%s decoded to %d bytes, not a whole %d-channel frame"
                % (label, len(raw), channels)
            )
        return len(raw) // frame_bytes

    def _require_encoder(self, *names):
        if not any(name in self.encoders for name in names):
            self.skipTest("ffmpeg has no encoder named %s" % " or ".join(names))

    # -- assertions -----------------------------------------------------

    def _assert_pcm_exact(self, actual, expected, channels, label):
        if actual == expected:
            return
        if len(actual) != len(expected):
            self.fail(
                "%s: decoded %d bytes, reference has %d"
                % (label, len(actual), len(expected))
            )
        limit = min(len(actual), len(expected))
        offset = next(index for index in range(limit) if actual[index] != expected[index])
        frame, within = divmod(offset, channels * 4)
        channel, byte = divmod(within, 4)
        base = frame * channels * 4 + channel * 4
        got = struct.unpack_from("<i", actual, base)[0]
        want = struct.unpack_from("<i", expected, base)[0]
        self.fail(
            "%s: first difference at frame %d channel %d (byte %d in sample): "
            "got %d, reference %d"
            % (label, frame, channel, byte, got, want)
        )

    def _assert_f32_exact(self, actual, expected, channels, label):
        if actual != expected:
            if len(actual) != len(expected):
                self.fail(
                    "%s: decoded %d bytes, reference has %d"
                    % (label, len(actual), len(expected))
                )
            offset = next(
                index for index in range(len(actual)) if actual[index] != expected[index]
            )
            frame, within = divmod(offset, channels * 4)
            channel = within // 4
            self.fail(
                "%s: float sample differs at frame %d channel %d"
                % (label, frame, channel)
            )

    def _channel_powers(self, raw, channels, frequencies, sample_format):
        if sample_format == "f32le":
            values = _as_array(raw, "f")
            scale = 1.0
        else:
            values = _as_array(raw, "i")
            scale = S32_SCALE
        frames = len(values) // channels
        usable = min(frames, FRAMES)
        result = []
        for channel in range(channels):
            samples = values[channel::channels][:usable]
            powers = []
            for frequency in frequencies:
                cosines, sines = _tone_basis(frequency)
                real = 0.0
                imaginary = 0.0
                for index in range(usable):
                    sample = samples[index]
                    real += sample * cosines[index]
                    imaginary += sample * sines[index]
                powers.append(
                    2.0 * math.hypot(real, imaginary) / (usable * scale)
                )
            result.append(tuple(powers))
        return result

    def _assert_tones(self, raw, channels, frequencies, minimum=0.05,
                      sample_format="s32le"):
        powers = self._channel_powers(raw, channels, frequencies, sample_format)
        for expected_index, channel_powers in enumerate(powers):
            best = max(range(len(frequencies)), key=channel_powers.__getitem__)
            self.assertEqual(
                best, expected_index,
                "channel %d is dominated by %.0f Hz, expected %.0f Hz: %r"
                % (expected_index, frequencies[best],
                   frequencies[expected_index],
                   [round(value, 4) for value in channel_powers]),
            )
            own = channel_powers[expected_index]
            self.assertGreater(
                own, minimum,
                "channel %d tone is too weak (%.5f), possible silent downmix"
                % (expected_index, own),
            )
            other_index = max(
                (index for index in range(len(frequencies))
                 if index != expected_index),
                key=channel_powers.__getitem__,
            )
            strongest_other = channel_powers[other_index]
            self.assertGreater(
                own, 5.0 * strongest_other,
                "channel %d leaks %.0f Hz (own %.5f, other %.5f)"
                % (expected_index, frequencies[other_index], own,
                   strongest_other),
            )

    def _assert_layout(self, path, layout, channels):
        stream = self._probe(path)
        self.assertEqual(int(stream["channels"]), channels, stream)
        self.assertEqual(stream.get("channel_layout"), layout, stream)
        self.assertEqual(int(stream["sample_rate"]), RATE, stream)
        return stream

    def _assert_lossless_roundtrip(self, codec, master, layout, frequencies,
                                   reference, bits, label):
        output = self.tmpdir / (label + CODEC_SUFFIX[codec])
        result = process(
            master, output,
            contracts.PostOptions(trim=False, codec=codec, bits=bits,
                                  manifest=False),
            {},
        )
        self.assertEqual(len(result), 1)
        produced = result[0]
        self.assertEqual(produced.path, output)
        self.assertEqual(produced.codec, codec)
        self.assertEqual(produced.layout, layout)
        self.assertEqual(produced.rate, RATE)
        self.assertEqual(produced.bits, bits)
        self.assertAlmostEqual(produced.end_s - produced.start_s, DURATION_S, places=9)
        stream = self._assert_layout(output, layout, len(frequencies))
        declared_bits = stream.get("bits_per_raw_sample")
        if declared_bits not in (None, ""):
            self.assertEqual(int(declared_bits), bits, stream)

        decoded = self._decode(output, "s32le")
        self.assertEqual(self._frame_count(decoded, len(frequencies), label), FRAMES)
        self._assert_pcm_exact(decoded, reference, len(frequencies), label)
        self._assert_tones(decoded, len(frequencies), frequencies)

    # -- lossless -------------------------------------------------------

    def test_lossless_7_1_roundtrip(self):
        cases = (
            ("flac", ("flac",)),
            ("wav", ("pcm_s24le",)),
            ("wavpack", ("wavpack",)),
        )
        for codec, encoders in cases:
            with self.subTest(codec=codec):
                self._require_encoder(*encoders)
                self._assert_lossless_roundtrip(
                    codec, self.m71_24, "7.1", FREQS_71, self.m71_24_raw,
                    bits=24, label="lossless-7.1-" + codec,
                )

    def test_float32_wav_and_wavpack_are_sample_exact(self):
        cases = (
            ("wav", ("pcm_f32le",)),
            ("wavpack", ("wavpack",)),
        )
        for codec, encoders in cases:
            with self.subTest(codec=codec):
                self._require_encoder(*encoders)
                output = self.tmpdir / ("float-exact-" + codec
                                        + CODEC_SUFFIX[codec])
                result = process(
                    self.f32_over, output,
                    contracts.PostOptions(trim=False, codec=codec, manifest=False),
                    {},
                )
                produced = result[0]
                self.assertEqual(produced.layout, "7.1")
                self.assertEqual(produced.rate, RATE)
                self.assertEqual(produced.bits, 32)
                self.assertAlmostEqual(
                    produced.end_s - produced.start_s, DURATION_S, places=9
                )
                stream = self._assert_layout(output, "7.1", 8)
                self.assertEqual(stream["sample_fmt"].rstrip("p"), "flt", stream)
                declared_bits = stream.get("bits_per_raw_sample")
                if declared_bits not in (None, ""):
                    self.assertEqual(int(declared_bits), 32, stream)

                decoded = self._decode(output, "f32le")
                self.assertEqual(self._frame_count(decoded, 8, codec), FRAMES)
                self._assert_f32_exact(decoded, self.f32_over_raw, 8, codec)
                floats = _as_array(decoded, "f")
                self.assertGreater(
                    max(abs(value) for value in floats), 1.0,
                    "over-full-scale samples must survive the float roundtrip",
                )
                self._assert_tones(decoded, 8, FREQS_71, minimum=0.05,
                                   sample_format="f32le")

    def test_float32_flac_default_reduces_to_24_bit_with_dither(self):
        self._require_encoder("flac")
        output = self.tmpdir / "float-flac.flac"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = process(
                self.f32_norm, output,
                contracts.PostOptions(trim=False, codec="flac"),
                {},
            )
        # The default depth is a choice, not a deviation: recorded, not warned.
        self.assertEqual([str(item.message) for item in caught], [])
        with Path(result[0].manifest_path).open("r", encoding="utf-8") as stream:
            encoded = json.load(stream)["output"]
        self.assertEqual(encoded["warnings"], [])
        self.assertEqual(len(encoded["notes"]), 1, encoded["notes"])
        self.assertIn("32-bit float source stored as 24-bit integer", encoded["notes"][0])
        self.assertIn("dither", encoded["notes"][0])
        produced = result[0]
        self.assertEqual(produced.bits, 24)
        self.assertEqual(produced.layout, "7.1")
        self.assertEqual(produced.rate, RATE)
        self.assertAlmostEqual(produced.end_s - produced.start_s, DURATION_S, places=9)
        stream = self._assert_layout(output, "7.1", 8)
        self.assertEqual(int(stream["bits_per_raw_sample"]), 24, stream)

        decoded = self._decode(output, "s32le")
        self.assertEqual(self._frame_count(decoded, 8, "float-to-flac"), FRAMES)
        quantized = _as_array(decoded, "i")
        source = _as_array(self.f32_norm_raw, "f")
        self.assertEqual(len(quantized), len(source))
        errors = [
            abs(quantized[index] / S32_SCALE - float(source[index]))
            for index in range(len(quantized))
        ]
        maximum = max(errors)
        mean = sum(errors) / len(errors)
        # Triangular high-pass dither adds noise on top of rounding. The
        # measured peak is 2.25 24-bit LSB; anything beyond 2.5 LSB means the
        # conversion is too coarse (for example a 16-bit intermediate).
        self.assertLessEqual(
            maximum, 2.5 * BIT_24_LSB,
            "24-bit FLAC error %.3f LSB exceeds the dither bound"
            % (maximum / BIT_24_LSB),
        )
        self.assertLessEqual(
            mean, 1.0 * BIT_24_LSB,
            "24-bit FLAC mean error %.3f LSB is too high" % (mean / BIT_24_LSB),
        )
        self._assert_tones(decoded, 8, FREQS_71, minimum=0.05)

    def test_bits32_wav_and_wavpack_preserve_full_32_bit_samples(self):
        cases = (
            ("wav", ("pcm_s32le",)),
            ("wavpack", ("wavpack",)),
        )
        for codec, encoders in cases:
            with self.subTest(codec=codec):
                self._require_encoder(*encoders)
                self._assert_lossless_roundtrip(
                    codec, self.m71_32, "7.1", FREQS_71, self.m71_32_raw,
                    bits=32, label="bits32-7.1-" + codec,
                )

    def test_alac_7_1_wide_roundtrip(self):
        self._require_encoder("alac")
        self._assert_lossless_roundtrip(
            "alac", self.m71w_24, "7.1(wide)", FREQS_71_WIDE,
            self.m71w_24_raw, bits=24, label="alac-7.1-wide",
        )

    def test_flac_bits32_when_the_installed_encoder_supports_it(self):
        self._require_encoder("flac")
        capability = self.tmpdir / "capability-flac32.flac"
        self._run([
            self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(self.m71_32), "-c:a", "flac", "-strict", "-2",
            "-bits_per_raw_sample", "32", "-y", str(capability),
        ])
        if self._probe(capability).get("bits_per_raw_sample") != "32":
            self.skipTest("installed FLAC encoder has no experimental 32-bit support")
        self._assert_lossless_roundtrip(
            "flac", self.m71_32, "7.1", FREQS_71, self.m71_32_raw,
            bits=32, label="bits32-7.1-flac",
        )

    def test_alac_rejects_32_bit_instead_of_silently_storing_24(self):
        self._require_encoder("alac")
        output = self.tmpdir / "alac-32.m4a"
        with self.assertRaises(contracts.UsageError) as raised:
            process(
                self.m71w_24, output,
                contracts.PostOptions(trim=False, codec="alac", bits=32,
                                      manifest=False), {},
            )
        self.assertIn("16, 24", str(raised.exception))
        self.assertFalse(output.exists())

    def test_alac_rejects_ordinary_7_1_with_alternatives(self):
        self._require_encoder("alac")
        output = self.tmpdir / "alac-ordinary-7.1.m4a"
        with self.assertRaises(contracts.UsageError) as raised:
            process(
                self.m71_24, output,
                contracts.PostOptions(trim=False, codec="alac", bits=24,
                                      manifest=False),
                {},
            )
        message = str(raised.exception)
        self.assertIn("alac", message)
        self.assertIn("7.1", message)
        self.assertIn("8 channels", message)
        for alternative in ("flac", "wav", "wavpack"):
            self.assertIn(alternative, message)
        self.assertFalse(output.exists())

    # -- lossy ----------------------------------------------------------

    def test_lossy_5_1_channel_order_and_timing(self):
        cases = (
            ("aac", ("aac",), {"5.1"}),
            ("opus", ("libopus", "opus"), {"5.1"}),
            # Raw AC-3/E-AC-3 expose their surround pair as 5.1(side). The
            # slot order is still FL FR FC LFE LS RS and is checked by tone.
            ("ac3", ("ac3",), {"5.1", "5.1(side)"}),
            ("eac3", ("eac3",), {"5.1", "5.1(side)"}),
        )
        for codec, encoders, layouts in cases:
            with self.subTest(codec=codec):
                self._require_encoder(*encoders)
                output = self.tmpdir / ("lossy-5.1-" + codec
                                        + CODEC_SUFFIX[codec])
                result = process(
                    self.m51_24, output,
                    contracts.PostOptions(trim=False, codec=codec,
                                          manifest=False),
                    {},
                )
                produced = result[0]
                self.assertEqual(produced.rate, RATE)
                self.assertIsNone(produced.bits)
                self.assertIn(produced.layout, layouts)
                stream = self._probe(output)
                self.assertEqual(int(stream["channels"]), 6, stream)
                self.assertIn(stream.get("channel_layout"), layouts, stream)
                self.assertEqual(int(stream["sample_rate"]), RATE, stream)
                self.assertEqual(produced.layout, stream.get("channel_layout"), stream)
                self.assertEqual(produced.rate, int(stream["sample_rate"]), stream)

                decoded = self._decode(output, "s32le")
                frames = self._frame_count(decoded, 6, codec)
                self.assertLessEqual(
                    abs(frames - FRAMES), 4096,
                    "%s decoded %d frames, expected about %d"
                    % (codec, frames, FRAMES),
                )
                self._assert_tones(decoded, 6, FREQS_51, minimum=0.05)

    def test_lossy_7_1_channel_order_where_the_codec_supports_it(self):
        for codec, encoder in (("aac", "aac"), ("opus", "libopus")):
            with self.subTest(codec=codec):
                self._require_encoder(encoder)
                output = self.tmpdir / ("lossy-7.1-" + codec + CODEC_SUFFIX[codec])
                [produced] = process(
                    self.m71_24, output,
                    contracts.PostOptions(trim=False, codec=codec, manifest=False), {},
                )
                self.assertEqual(produced.layout, "7.1")
                self._assert_layout(output, "7.1", 8)
                decoded = self._decode(output, "s32le")
                frames = self._frame_count(decoded, 8, codec)
                self.assertLessEqual(abs(frames - FRAMES), 4096)
                self._assert_tones(decoded, 8, FREQS_71, minimum=0.05)

    def test_libopus_family_one_preserves_5_0_and_6_1_order(self):
        self._require_encoder("libopus")
        cases = (
            ("5.0", (396, 468, 564, 652, 764)),
            ("6.1", (396, 468, 564, 56, 652, 764, 876)),
        )
        for layout, frequencies in cases:
            with self.subTest(layout=layout):
                master = self._make_master(
                    "opus-" + layout + ".wav", layout, frequencies,
                    (0.25,) * len(frequencies), "pcm_s24le",
                )
                output = self.tmpdir / ("opus-" + layout + ".opus")
                [produced] = process(
                    master, output,
                    contracts.PostOptions(trim=False, codec="opus", manifest=False), {},
                )
                self.assertEqual(produced.layout, layout)
                decoded = self._decode(output, "s32le")
                self._assert_tones(decoded, len(frequencies), frequencies)

    # -- refusals and adaptation ---------------------------------------

    def test_unsupported_7_1_layout_refusal_names_alternatives(self):
        self._require_encoder("eac3")
        output = self.tmpdir / "eac3-7.1.eac3"
        with self.assertRaises(contracts.UsageError) as raised:
            process(
                self.m71_24, output,
                contracts.PostOptions(trim=False, codec="eac3", manifest=False),
                {},
            )
        message = str(raised.exception)
        self.assertIn("eac3", message)
        self.assertIn("7.1", message)
        self.assertIn("8 channels", message)
        for alternative in ("flac", "wav", "wavpack"):
            self.assertIn(alternative, message)
        self.assertFalse(output.exists())

    def test_missing_encoder_reports_installation(self):
        wrapper = self.tmpdir / "ffmpeg-without-flac"
        wrapper.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"-hide_banner\" ] && [ \"$2\" = \"-encoders\" ]; then\n"
            "    %s \"$@\" | grep -v ' flac '\n"
            "    exit 0\n"
            "fi\n"
            "exec %s \"$@\"\n"
            % (shlex.quote(self.ffmpeg), shlex.quote(self.ffmpeg))
        )
        wrapper.chmod(0o755)
        output = self.tmpdir / "missing-encoder.flac"
        script = (
            "import sys\n"
            "from pathlib import Path\n"
            "from afd import contracts\n"
            "from afd.post import process\n"
            "try:\n"
            "    process(Path(sys.argv[1]), Path(sys.argv[2]),\n"
            "            contracts.PostOptions(trim=False, codec='flac',\n"
            "                                  bits=24, manifest=False), {})\n"
            "except contracts.MissingDependency as exc:\n"
            "    print('ENCODER_MISSING:' + str(exc))\n"
            "    raise SystemExit(0)\n"
            "except BaseException as exc:\n"
            "    print('UNEXPECTED:%s:%s' % (type(exc).__name__, exc))\n"
            "    raise SystemExit(1)\n"
            "print('NO_ERROR')\n"
            "raise SystemExit(2)\n"
        )
        environment = os.environ.copy()
        environment["AFD_FFMPEG"] = str(wrapper)
        child = subprocess.run(
            [sys.executable, "-c", script, str(self.m71_24), str(output)],
            cwd=str(REPO_ROOT), env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            timeout=180,
        )
        stdout = child.stdout.decode("utf-8", "replace").strip()
        stderr = child.stderr.decode("utf-8", "replace")
        self.assertEqual(
            child.returncode, 0,
            "child failed (%d): %s\n%s" % (child.returncode, stdout, stderr),
        )
        self.assertTrue(
            stdout.startswith("ENCODER_MISSING:"),
            "missing encoder was not reported: %r\n%s" % (stdout, stderr),
        )
        message = stdout.split(":", 1)[1]
        self.assertIn("flac", message)
        self.assertIn("not installed", message)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
