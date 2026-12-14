"""Consumer-visible integration tests for afd.post.

Every signal is synthesized with ffmpeg lavfi into a scratch directory, trimmed
by ``afd.post.process`` and checked by decoding the written file back to raw PCM.
No repository media and no audio server are involved.
"""
from __future__ import annotations

import array
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

from afd import contracts, formats
from afd.post import analyze, process
from tests.scratch import scratch_root

SCRATCH = scratch_root("post-process-tests")
FFMPEG = contracts.tool("ffmpeg")
FFPROBE = contracts.tool("ffprobe")
HAVE_TOOLS = shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None

RAW_CODECS = {"s16le": "pcm_s16le", "f32le": "pcm_f32le"}
ARRAY_TYPES = {"s16le": "h", "f32le": "f"}

# A positive offset keeps every gated sample above the default -80 dBFS
# threshold, including the exact first and last sample of a gate.
TONE = "0.2+0.1*sin(2*PI*500.25*t)"


def _run(command):
    result = subprocess.run(
        list(command), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if result.returncode:
        raise AssertionError(
            "command failed with exit code %d: %s\n%s"
            % (result.returncode, " ".join(command),
               result.stderr.decode("utf-8", "replace").strip())
        )
    return result


def _decode(path, sample_format="s16le"):
    """Decode the first audio stream of ``path`` to a flat interleaved array."""
    values = array.array(ARRAY_TYPES[sample_format])
    data = _run([
        FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(path), "-map", "0:a:0",
        "-f", sample_format, "-acodec", RAW_CODECS[sample_format], "pipe:1",
    ]).stdout
    if len(data) % values.itemsize:
        raise AssertionError("decoder returned a partial %s sample" % sample_format)
    values.frombytes(data)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _probe(path):
    data = _run([
        FFPROBE, "-v", "error", "-select_streams", "a:0",
        "-show_entries",
        "stream=sample_rate,channels,channel_layout,sample_fmt,bits_per_raw_sample",
        "-of", "json", str(path),
    ]).stdout
    streams = json.loads(data.decode("utf-8"))["streams"]
    if not streams:
        raise AssertionError("no audio stream in %s" % path)
    return streams[0]


def _assert_finite_json(test, value):
    if isinstance(value, dict):
        for key, item in value.items():
            test.assertIsInstance(key, str)
            _assert_finite_json(test, item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_finite_json(test, item)
    elif isinstance(value, float):
        test.assertTrue(math.isfinite(value), "non-finite number %r" % (value,))
    elif isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return
    else:
        test.fail("value is not representable as JSON: %r" % (value,))


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class PostProcessTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="process-", dir=str(SCRATCH)))

    def tearDown(self):
        shutil.rmtree(str(self.work), ignore_errors=True)

    # -- signal synthesis -------------------------------------------------

    def master(self, name, expression, layout="mono", rate=8000,
               duration=2.0, sample_format="s16"):
        path = self.work / (name + ".wav")
        channel_count = len(formats.layout_channels(layout))
        if expression.count("|") + 1 != channel_count:
            raise AssertionError(
                "%s needs %d expressions, got %r" % (layout, channel_count, expression)
            )
        codec = "pcm_f32le" if sample_format == "f32" else "pcm_s16le"
        spec = "aevalsrc=exprs=%s:s=%d:channel_layout=%s:duration=%s" % (
            expression, rate, layout, float(duration),
        )
        _run([
            FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", spec,
            "-c:a", codec, "-ar", str(rate), str(path),
        ])
        return path

    def manifest(self, output):
        self.assertIsNotNone(output.manifest_path, "manifest path was not returned")
        path = Path(output.manifest_path)
        self.assertTrue(path.is_file(), "manifest missing: %s" % path)
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream)

    def run_process(self, master, name, options, context=None):
        return process(master, self.work / name, options, context or {})

    # -- trimming ---------------------------------------------------------

    def test_trim_keeps_every_program_sample_with_exact_padding(self):
        master = self.master(
            "tone",
            "if(gte(t\\,0.5)*lt(t\\,1.3)\\,%s\\,0)" % TONE,
            duration=2.5,
        )
        analysis = analyze(master)
        self.assertEqual(analysis.rate, 8000)
        self.assertEqual([channel.name for channel in analysis.channels], ["FC"])
        self.assertEqual(len(analysis.sections), 1)
        start_s, end_s = analysis.sections[0]
        self.assertAlmostEqual(start_s, 0.5, delta=1.0 / 8000)
        self.assertAlmostEqual(end_s, 1.3, delta=1.0 / 8000)
        self.assertAlmostEqual(analysis.leading_silence_s, 0.5, delta=1.0 / 8000)
        self.assertAlmostEqual(analysis.trailing_silence_s, 1.2, delta=1.0 / 8000)
        self.assertTrue(analysis.channels[0].active)
        self.assertGreater(analysis.channels[0].peak_dbfs, -80.0)

        [output] = self.run_process(master, "trimmed.flac",
                                    contracts.PostOptions(bits=16))
        self.assertEqual(output.codec, "flac")
        self.assertEqual(output.layout, "mono")
        self.assertEqual(output.rate, 8000)
        self.assertEqual(output.bits, 16)

        manifest = self.manifest(output)
        trim = manifest["trim"]
        self.assertEqual(trim["enabled"], True)
        self.assertEqual(trim["pad_s"], 0.05)
        self.assertLessEqual(abs(trim["program_start_sample"] - 4000), 1)
        self.assertLessEqual(abs(trim["program_end_sample"] - 10400), 1)
        self.assertLessEqual(abs(trim["start_sample"] - 3600), 1)
        self.assertLessEqual(abs(trim["end_sample"] - 10800), 1)
        self.assertLessEqual(abs(trim["leading_padding_samples"] - 400), 1)
        self.assertLessEqual(abs(trim["trailing_padding_samples"] - 400), 1)

        actual = _decode(output.path, "s16le")
        master_pcm = _decode(master, "s16le")
        self.assertEqual(len(master_pcm), 2.5 * 8000)
        self.assertEqual(len(actual), trim["end_sample"] - trim["start_sample"])
        self.assertLessEqual(abs(len(actual) - 7200), 1)
        # Every kept sample, padding included, is the master's own sample.
        self.assertEqual(actual, master_pcm[trim["start_sample"]:trim["end_sample"]])
        # And every one of the 6400 program samples is present.
        offset = 4000 - trim["start_sample"]
        self.assertGreaterEqual(offset, 0)
        self.assertLessEqual(offset + 6400, len(actual))
        self.assertEqual(actual[offset:offset + 6400], master_pcm[4000:10400])

        info = _probe(output.path)
        self.assertEqual(int(info["sample_rate"]), 8000)
        self.assertEqual(int(info["channels"]), 1)

    def test_quiet_fade_above_default_threshold_is_not_eaten(self):
        fade = (
            "if(gte(t\\,0.25)*lt(t\\,1.75)\\,"
            "if(lt(t\\,0.75)\\,0.001+0.598*(t-0.25)\\,"
            "if(gt(t\\,1.25)\\,0.001+0.598*(1.75-t)\\,0.3))\\,0)"
        )
        master = self.master("fade", fade, duration=2.5, sample_format="f32")
        analysis = analyze(master)
        self.assertEqual(len(analysis.sections), 1)
        start_s, end_s = analysis.sections[0]
        self.assertAlmostEqual(start_s, 0.25, delta=1.0 / 8000)
        self.assertAlmostEqual(end_s, 1.75, delta=1.0 / 8000)
        # The quietest end of the fade is -60 dBFS, still above the default.
        self.assertGreater(analysis.channels[0].peak_dbfs, -20.0)

        [output] = self.run_process(
            master, "fade-out.wav",
            contracts.PostOptions(codec="wav", bits=32, pad_s=0.05),
        )
        self.assertEqual(output.codec, "wav")
        self.assertEqual(output.layout, "mono")
        self.assertEqual(output.bits, 32)

        manifest = self.manifest(output)
        trim = manifest["trim"]
        self.assertLessEqual(abs(trim["program_start_sample"] - 2000), 1)
        self.assertLessEqual(abs(trim["program_end_sample"] - 14000), 1)

        actual = _decode(output.path, "f32le")
        master_pcm = _decode(master, "f32le")
        self.assertEqual(len(actual), trim["end_sample"] - trim["start_sample"])
        self.assertLessEqual(abs(len(actual) - 12800), 1)
        self.assertEqual(actual, master_pcm[trim["start_sample"]:trim["end_sample"]])
        # The first and last fade samples are quiet but still present verbatim.
        offset = 2000 - trim["start_sample"]
        self.assertGreaterEqual(offset, 0)
        self.assertLessEqual(offset + 12000, len(actual))
        self.assertGreater(actual[offset], 0.0009)
        self.assertLess(actual[offset], 0.002)
        self.assertGreater(actual[offset + 11999], 0.0009)
        self.assertLess(actual[offset + 11999], 0.002)

    def test_lfe_only_program_is_retained(self):
        silent = "0"
        lfe_tone = "if(gte(t\\,0.4)*lt(t\\,1.1)\\,%s\\,0)" % TONE
        master = self.master(
            "lfe", "|".join((silent, silent, silent, lfe_tone, silent, silent)),
            layout="5.1", duration=1.5,
        )
        analysis = analyze(master)
        self.assertEqual([channel.name for channel in analysis.channels],
                         ["FL", "FR", "FC", "LFE", "BL", "BR"])
        active = [channel.name for channel in analysis.channels if channel.active]
        self.assertEqual(active, ["LFE"])

        [output] = self.run_process(master, "lfe.flac",
                                    contracts.PostOptions(bits=16))
        self.assertEqual(output.codec, "flac")
        self.assertEqual(output.layout, "5.1")
        self.assertEqual(output.rate, 8000)
        info = _probe(output.path)
        self.assertEqual(int(info["channels"]), 6)
        self.assertEqual(info["channel_layout"], "5.1")

        actual = _decode(output.path, "s16le")
        master_pcm = _decode(master, "s16le")
        trim = self.manifest(output)["trim"]
        self.assertEqual(len(actual),
                         6 * (trim["end_sample"] - trim["start_sample"]))
        self.assertLessEqual(abs(len(actual) // 6 - 6400), 1)
        self.assertEqual(actual,
                         master_pcm[6 * trim["start_sample"]:6 * trim["end_sample"]])
        lfe = actual[3::6]
        self.assertGreater(max(lfe), 1000)
        for channel in (0, 1, 2, 4, 5):
            self.assertEqual(max(actual[channel::6]), 0)

    def test_all_silent_input_raises_and_writes_nothing(self):
        master = self.master("silent", "0", duration=1.0)
        analysis = analyze(master)
        self.assertEqual(analysis.sections, ())
        self.assertIsNone(analysis.channels[0].peak_dbfs)

        out = self.work / "silent.flac"
        with self.assertRaises(contracts.TargetNotFound):
            process(master, out, contracts.PostOptions(bits=16), {})
        self.assertFalse(out.exists())
        self.assertFalse(Path(str(out) + ".json").exists())
        self.assertEqual(sorted(path.name for path in self.work.iterdir()),
                         ["silent.wav"])

    def test_trim_false_keeps_the_whole_master(self):
        master = self.master(
            "whole",
            "if(gte(t\\,0.5)*lt(t\\,1.0)\\,%s\\,0)" % TONE,
            duration=2.0,
        )
        [output] = self.run_process(
            master, "whole.flac", contracts.PostOptions(trim=False, bits=16),
        )
        self.assertEqual(output.rate, 8000)
        trim = self.manifest(output)["trim"]
        self.assertEqual(trim["enabled"], False)
        self.assertEqual(trim["pad_s"], 0.0)
        self.assertEqual(trim["source_samples"], 16000)
        self.assertEqual(trim["start_sample"], 0)
        self.assertEqual(trim["end_sample"], 16000)
        self.assertEqual(trim["program_start_sample"], 0)
        self.assertEqual(trim["program_end_sample"], 16000)
        self.assertEqual(trim["leading_padding_samples"], 0)
        self.assertEqual(trim["trailing_padding_samples"], 0)

        actual = _decode(output.path, "s16le")
        master_pcm = _decode(master, "s16le")
        self.assertEqual(len(actual), 16000)
        self.assertEqual(actual, master_pcm)
        self.assertEqual(analyze(output.path).sections, ((0.5, 1.0),))

    def test_split_writes_three_numbered_files_with_exact_boundaries(self):
        gates = (
            "(gte(t\\,0.4)*lt(t\\,0.8)"
            "+gte(t\\,3.0)*lt(t\\,3.4)"
            "+gte(t\\,5.6)*lt(t\\,6.0))*(%s)" % TONE
        )
        master = self.master("sections", gates, duration=6.4)
        analysis = analyze(master)
        self.assertEqual(len(analysis.sections), 3)
        for section, expected in zip(analysis.sections,
                                     ((0.4, 0.8), (3.0, 3.4), (5.6, 6.0))):
            self.assertAlmostEqual(section[0], expected[0], delta=1.0 / 8000)
            self.assertAlmostEqual(section[1], expected[1], delta=1.0 / 8000)

        outputs = self.run_process(
            master, "parts.flac",
            contracts.PostOptions(bits=16, split=True),
        )
        self.assertEqual([Path(item.path).name for item in outputs],
                         ["parts-01.flac", "parts-02.flac", "parts-03.flac"])
        self.assertEqual(
            sorted(path.name for path in self.work.iterdir()),
            ["parts-01.flac", "parts-01.flac.json",
             "parts-02.flac", "parts-02.flac.json",
             "parts-03.flac", "parts-03.flac.json",
             "sections.wav"],
        )

        master_pcm = _decode(master, "s16le")
        master_frames = len(master_pcm)
        expected_cut = ((2800, 6800), (23600, 27600), (44400, 48400))
        for index, (output, (cut_start, cut_end)) in enumerate(
                zip(outputs, expected_cut), 1):
            with self.subTest(index=index):
                manifest = self.manifest(output)
                trim = manifest["trim"]
                self.assertLessEqual(abs(trim["start_sample"] - cut_start), 1)
                self.assertLessEqual(abs(trim["end_sample"] - cut_end), 1)
                self.assertEqual(trim["source_samples"], master_frames)
                actual = _decode(output.path, "s16le")
                self.assertEqual(len(actual),
                                 trim["end_sample"] - trim["start_sample"])
                self.assertLessEqual(abs(len(actual) - 4000), 1)
                self.assertEqual(actual,
                                 master_pcm[trim["start_sample"]:trim["end_sample"]])
                self.assertAlmostEqual(output.start_s,
                                       trim["start_sample"] / 8000.0, places=9)
                self.assertAlmostEqual(output.end_s,
                                       trim["end_sample"] / 8000.0, places=9)

    # -- channels ---------------------------------------------------------

    def test_fold_of_stereo_program_in_7_1_produces_stereo_only(self):
        left = "if(gte(t\\,0.4)*lt(t\\,1.1)\\,0.2+0.1*sin(2*PI*500.25*t)\\,0)"
        right = "if(gte(t\\,0.4)*lt(t\\,1.1)\\,0.2+0.1*sin(2*PI*700.25*t)\\,0)"
        expression = "|".join((left, right, "0", "0", "0", "0", "0", "0"))
        master = self.master("wide", expression, layout="7.1", duration=1.5)

        analysis = analyze(master)
        self.assertEqual(len(analysis.channels), 8)
        self.assertEqual([channel.name for channel in analysis.channels if channel.active],
                         ["FL", "FR"])

        [output] = self.run_process(
            master, "folded.flac", contracts.PostOptions(bits=16, fold=True),
        )
        self.assertEqual(output.layout, "stereo")
        self.assertEqual(output.codec, "flac")
        info = _probe(output.path)
        self.assertEqual(int(info["channels"]), 2)
        self.assertEqual(info["channel_layout"], "stereo")

        actual = _decode(output.path, "s16le")
        master_pcm = _decode(master, "s16le")
        trim = self.manifest(output)["trim"]
        self.assertEqual(len(actual), 2 * (trim["end_sample"] - trim["start_sample"]))
        self.assertLessEqual(abs(len(actual) // 2 - 6400), 1)
        self.assertEqual(actual[0::2],
                         master_pcm[0::8][trim["start_sample"]:trim["end_sample"]])
        self.assertEqual(actual[1::2],
                         master_pcm[1::8][trim["start_sample"]:trim["end_sample"]])
        self.assertGreater(max(actual[0::2]), 1000)
        self.assertGreater(max(actual[1::2]), 1000)

    # -- analysis, warnings and manifests ---------------------------------

    def test_over_full_scale_float_is_reported_before_integer_encode(self):
        master = self.master(
            "overs",
            "1.125+0.375*sin(2*PI*440*t)",
            duration=1.0, sample_format="f32",
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            [output] = self.run_process(master, "overs.flac",
                                        contracts.PostOptions(bits=16))
        self.assertEqual(output.bits, 16)
        self.assertEqual(int(_probe(output.path)["bits_per_raw_sample"]), 16)

        manifest = self.manifest(output)
        self.assertGreater(manifest["analysis"]["over_full_scale_samples"], 0)
        encoded = manifest["output"]["warnings"]
        self.assertTrue(any("exceed full scale" in message for message in encoded),
                        encoded)
        runtime = [item for item in caught
                   if issubclass(item.category, RuntimeWarning)
                   and "exceed full scale" in str(item.message)]
        self.assertTrue(runtime, "no RuntimeWarning about full scale")
        self.assertTrue(any(str(output.path) in str(item.message)
                            for item in runtime))

    def test_only_a_requested_depth_reduction_is_a_warning(self):
        """A float capture into default FLAC is every ordinary run; it must be
        silent. Asking for fewer bits than the capture has is a loss to report."""
        master = self.master(
            "float", "if(gte(t\\,0.4)*lt(t\\,1.0)\\,%s\\,0)" % TONE,
            duration=1.5, sample_format="f32",
        )
        cases = (
            # (options, bits, warned, noted)
            (contracts.PostOptions(), 24, False, True),
            (contracts.PostOptions(bits=24), 24, True, False),
            (contracts.PostOptions(bits=16), 16, True, False),
            (contracts.PostOptions(codec="wav"), 32, False, False),
            (contracts.PostOptions(codec="wavpack", bits=16), 16, True, False),
        )
        for number, (options, bits, warned, noted) in enumerate(cases):
            with self.subTest(codec=options.codec, bits=options.bits):
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    [output] = self.run_process(master, "depth-%d" % number, options)
                self.assertEqual(output.bits, bits)
                encoded = self.manifest(output)["output"]
                raised = [str(item.message) for item in caught
                          if issubclass(item.category, RuntimeWarning)]
                if warned:
                    self.assertEqual(len(encoded["warnings"]), 1, encoded)
                    self.assertIn("%d-bit" % bits, encoded["warnings"][0])
                    self.assertIn("dither", encoded["warnings"][0])
                    self.assertEqual(len(raised), 1, raised)
                    self.assertIn(encoded["warnings"][0], raised[0])
                else:
                    self.assertEqual(encoded["warnings"], [])
                    self.assertEqual(raised, [])
                if noted:
                    self.assertEqual(len(encoded["notes"]), 1, encoded)
                    self.assertIn("%d-bit" % bits, encoded["notes"][0])
                    self.assertIn("default", encoded["notes"][0])
                else:
                    self.assertEqual(encoded["notes"], [])

        integer = self.master(
            "integer", "if(gte(t\\,0.4)*lt(t\\,1.0)\\,%s\\,0)" % TONE, duration=1.5)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            [output] = self.run_process(integer, "same-depth", contracts.PostOptions())
        encoded = self.manifest(output)["output"]
        self.assertEqual((output.bits, encoded["warnings"], encoded["notes"]), (16, [], []))
        self.assertEqual(caught, [])

    def test_manifest_preserves_context_and_has_finite_stable_fields(self):
        master = self.master(
            "manifest",
            "if(gte(t\\,0.5)*lt(t\\,1.0)\\,%s\\,0)" % TONE,
            duration=2.0,
        )
        context = {
            "source": {
                "sink": "afd_sink",
                "application": "playback",
                "tags": ["one", "two", None],
            },
            "capture": {
                "backend": "ffmpeg-pulse",
                "started_at": 1700000000.25,
                "warnings": [],
                "spec": {"format": "s16le", "rate": 8000, "channels": 1},
            },
        }
        snapshot = json.loads(json.dumps(context))
        [output] = process(
            master, self.work / "manifest.flac",
            contracts.PostOptions(bits=16), context,
        )
        self.assertEqual(context, snapshot)
        self.assertEqual(output.manifest_path,
                         Path(str(output.path) + ".json"))

        manifest_path = Path(output.manifest_path)
        text = manifest_path.read_text(encoding="utf-8")
        manifest = json.loads(text)
        self.assertEqual(set(manifest),
                         {"schema", "tool", "source", "capture",
                          "trim", "analysis", "output"})
        self.assertEqual(manifest["schema"], contracts.MANIFEST_SCHEMA)
        self.assertEqual(manifest["source"], context["source"])
        self.assertEqual(manifest["capture"], context["capture"])
        self.assertEqual(manifest["tool"]["name"], "afd.post")
        self.assertIn("ffmpeg", manifest["tool"]["ffmpeg"])

        self.assertTrue({
            "enabled", "threshold_db", "min_silence_s", "pad_s", "split",
            "split_gap_s", "source_samples", "program_start_sample",
            "program_end_sample", "program_start_s", "program_end_s",
            "start_sample", "end_sample", "start_s", "end_s",
            "leading_padding_samples", "trailing_padding_samples",
        }.issubset(manifest["trim"]))
        analysis = manifest["analysis"]
        self.assertTrue({
            "duration_s", "rate", "layout", "effective_layout", "channels",
            "loudness", "leading_silence_s", "trailing_silence_s", "sections",
            "duplicates", "over_full_scale_samples",
        }.issubset(analysis))
        self.assertEqual(analysis["rate"], 8000)
        self.assertEqual(analysis["layout"], "mono")
        self.assertEqual(analysis["over_full_scale_samples"], 0)
        self.assertEqual(analysis["channels"][0]["name"], "FC")
        self.assertTrue({
            "integrated_lufs", "range_lu", "true_peak_dbtp",
        }.issubset(analysis["loudness"]))

        encoded = manifest["output"]
        self.assertTrue({
            "path", "codec", "container", "encoder", "layout", "rate", "bits",
            "duration", "samples", "bytes", "sha256", "source_samples",
            "source_rate", "warnings", "notes",
        }.issubset(encoded))
        self.assertEqual(encoded["path"], str(output.path))
        self.assertEqual(encoded["codec"], "flac")
        self.assertEqual(encoded["container"], "flac")
        self.assertEqual(encoded["layout"], "mono")
        self.assertEqual(encoded["rate"], 8000)
        self.assertEqual(encoded["bits"], 16)
        self.assertEqual(encoded["source_rate"], 8000)
        self.assertEqual(encoded["source_samples"],
                         manifest["trim"]["end_sample"] - manifest["trim"]["start_sample"])
        self.assertEqual(encoded["bytes"], output.path.stat().st_size)
        digest = hashlib.sha256(output.path.read_bytes()).hexdigest()
        self.assertEqual(encoded["sha256"], digest)
        self.assertEqual(len(encoded["sha256"]), 64)
        self.assertEqual(encoded["warnings"], [])
        self.assertEqual(encoded["samples"], encoded["source_samples"])
        self.assertAlmostEqual(encoded["duration"],
                               encoded["samples"] / 8000.0, places=9)

        _assert_finite_json(self, manifest)
        json.dumps(manifest, allow_nan=False)
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)

    def test_missing_suffix_is_filled_from_the_codec(self):
        master = self.master(
            "suffix",
            "if(gte(t\\,0.5)*lt(t\\,1.0)\\,%s\\,0)" % TONE,
            duration=2.0,
        )
        [output] = process(
            master, self.work / "suffixless",
            contracts.PostOptions(bits=16), {},
        )
        self.assertEqual(output.path, self.work / "suffixless.flac")
        self.assertTrue(output.path.is_file())
        self.assertEqual(output.manifest_path,
                         self.work / "suffixless.flac.json")
        self.assertTrue(output.manifest_path.is_file())
        self.assertEqual(_probe(output.path)["sample_fmt"], "s16")
        self.assertLessEqual(abs(len(_decode(output.path, "s16le")) - 4800), 1)


if __name__ == "__main__":
    unittest.main()
