"""`PostOptions.select`: channel extraction from a master wider than its program.

A capture sink that is 7.1 holds a 5.1 or a stereo program on its own
positions and silence on the rest. Selecting the program's layout must write
exactly those channels, untouched and in order, and must never throw away a
channel that turned out to carry signal. Signals are synthesized with ffmpeg
lavfi under /fast/scratch/afdlp/post/process-tests.
"""
from __future__ import annotations

import array
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

from afd import contracts, formats
from afd.post import process

SCRATCH = Path("/fast/scratch/afdlp/post/process-tests")
FFMPEG = contracts.tool("ffmpeg")
FFPROBE = contracts.tool("ffprobe")
HAVE_TOOLS = shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None

RATE = 8000
RAW = {"s16le": ("pcm_s16le", "h"), "f32le": ("pcm_f32le", "f")}
SEVEN_ONE = formats.layout_channels("7.1")
# One frequency per position, so a channel that moved is a different signal.
FREQUENCY = {name: 300.25 + 110 * index for index, name in enumerate(SEVEN_ONE)}


def _tone(name, level="0.1", start=0.4, stop=1.1):
    """Gated tone for one position; the offset keeps every sample audible."""
    return "if(gte(t\\,%s)*lt(t\\,%s)\\,2*%s+%s*sin(2*PI*%s*t)\\,0)" % (
        start, stop, level, level, FREQUENCY[name])


def _decode(path, sample_format):
    codec, typecode = RAW[sample_format]
    data = subprocess.run(
        [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path),
         "-map", "0:a:0", "-f", sample_format, "-acodec", codec, "pipe:1"],
        check=True, stdout=subprocess.PIPE,
    ).stdout
    values = array.array(typecode)
    values.frombytes(data)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _probe(path):
    data = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=channels,channel_layout", "-of", "json", str(path)],
        check=True, stdout=subprocess.PIPE,
    ).stdout
    return json.loads(data.decode("utf-8"))["streams"][0]


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class SelectTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.work = Path(tempfile.mkdtemp(prefix="select-", dir=str(SCRATCH)))

    def tearDown(self):
        shutil.rmtree(str(self.work), ignore_errors=True)

    def master(self, name, signals, layout="7.1", sample_format="s16"):
        """Master in `layout`; `signals` maps a position to its expression."""
        channels = formats.layout_channels(layout)
        unknown = set(signals) - set(channels)
        if unknown:
            raise AssertionError("%s has no %s" % (layout, sorted(unknown)))
        path = self.work / (name + ".wav")
        spec = "aevalsrc=exprs=%s:s=%d:channel_layout=%s:duration=1.5" % (
            "|".join(signals.get(channel, "0") for channel in channels), RATE, layout)
        subprocess.run(
            [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", spec,
             "-c:a", "pcm_f32le" if sample_format == "f32" else "pcm_s16le", str(path)],
            check=True,
        )
        return path

    def select(self, master, name, layout, **options):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            [output] = process(
                master, self.work / name,
                contracts.PostOptions(select=layout, **options), {},
            )
        with Path(output.manifest_path).open("r", encoding="utf-8") as stream:
            manifest = json.load(stream)
        return output, manifest, [str(item.message) for item in caught
                                  if issubclass(item.category, RuntimeWarning)]

    def assert_channels_are_the_masters(self, output, manifest, master, audible,
                                        sample_format="s16le"):
        """Every output channel equals, sample for sample, the 7.1 master's
        channel of the same name over the encoded range; `audible` are the
        positions that must carry the test signal."""
        kept = formats.layout_channels(output.layout)
        trim = manifest["trim"]
        start, end = trim["start_sample"], trim["end_sample"]
        self.assertEqual((trim["program_start_sample"], trim["program_end_sample"]),
                         (int(0.4 * RATE), int(1.1 * RATE)))
        actual = _decode(output.path, sample_format)
        expected = _decode(master, sample_format)
        self.assertEqual(len(actual), len(kept) * (end - start))
        for position, name in enumerate(kept):
            column = expected[SEVEN_ONE.index(name)::8][start:end]
            self.assertEqual(actual[position::len(kept)], column, name)
            self.assertEqual(max(column) > 0, name in audible, name)

    def test_side_surround_program_in_7_1_becomes_5_1_side(self):
        program = formats.layout_channels("5.1(side)")
        master = self.master("side", {name: _tone(name) for name in program})
        output, manifest, messages = self.select(master, "side.flac", "5.1(side)", bits=16)

        self.assertEqual(output.layout, "5.1(side)")
        info = _probe(output.path)
        self.assertEqual((int(info["channels"]), info["channel_layout"]), (6, "5.1(side)"))
        self.assert_channels_are_the_masters(output, manifest, master, program)
        self.assertEqual(manifest["output"]["layout"], "5.1(side)")
        self.assertEqual(
            manifest["output"]["select"],
            {"requested": "5.1(side)", "applied": True, "blocked_by": []},
        )
        self.assertEqual(manifest["analysis"]["layout"], "7.1")
        self.assertEqual(manifest["analysis"]["effective_layout"], "5.1(side)")
        self.assertEqual(manifest["output"]["warnings"], [])
        self.assertEqual(messages, [])

    def test_selection_is_sample_exact_in_float_and_keeps_master_order(self):
        # Asking for the back pair of a 7.1 master must not reorder anything:
        # quad is FL FR BL BR, and those are positions 0, 1, 4, 5 of the master.
        program = formats.layout_channels("quad")
        signals = {name: _tone(name, level="0.3") for name in program}
        master = self.master("quad", signals, sample_format="f32")
        output, manifest, _ = self.select(master, "quad-out.wav", "quad", codec="wav")

        self.assertEqual(output.layout, "quad")
        self.assertEqual(output.bits, 32)
        self.assertEqual(formats.layout_channels(output.layout), program)
        self.assert_channels_are_the_masters(
            output, manifest, master, program, sample_format="f32le")

    def test_stereo_program_in_7_1_becomes_stereo(self):
        master = self.master("stereo", {"FL": _tone("FL"), "FR": _tone("FR")})
        output, manifest, messages = self.select(master, "stereo.flac", "stereo", bits=16)

        self.assertEqual(output.layout, "stereo")
        self.assertEqual(_probe(output.path)["channel_layout"], "stereo")
        self.assert_channels_are_the_masters(output, manifest, master, ("FL", "FR"))
        self.assertTrue(manifest["output"]["select"]["applied"])
        self.assertEqual(messages, [])

    def test_active_channel_outside_the_selection_keeps_the_full_layout(self):
        program = formats.layout_channels("5.1(side)")
        signals = {name: _tone(name) for name in program}
        # A rear effect well inside the program that the selection would lose.
        signals["BL"] = _tone("BL", level="0.01", start=0.6, stop=0.7)
        master = self.master("rear", signals)
        output, manifest, messages = self.select(master, "rear.flac", "5.1(side)", bits=16)

        self.assertEqual(output.layout, "7.1")
        self.assertEqual(int(_probe(output.path)["channels"]), 8)
        self.assert_channels_are_the_masters(
            output, manifest, master, program + ("BL",))
        self.assertEqual(
            manifest["output"]["select"],
            {"requested": "5.1(side)", "applied": False, "blocked_by": ["BL"]},
        )
        reported = [text for text in manifest["output"]["warnings"]
                    if "5.1(side)" in text]
        self.assertEqual(len(reported), 1, manifest["output"]["warnings"])
        self.assertIn("BL", reported[0])
        self.assertNotIn("BR", reported[0])
        self.assertIn("7.1", reported[0])
        self.assertTrue(
            any(reported[0] in text and str(output.path) in text for text in messages),
            messages,
        )

    def test_noise_below_the_threshold_does_not_block_the_selection(self):
        signals = {"FL": _tone("FL"), "FR": _tone("FR"),
                   "SL": "0.00005*sin(2*PI*50*t)"}
        master = self.master("hum", signals, sample_format="f32")
        output, manifest, messages = self.select(master, "hum.flac", "stereo")

        self.assertEqual(output.layout, "stereo")
        self.assertTrue(manifest["output"]["select"]["applied"])
        side = manifest["analysis"]["channels"][SEVEN_ONE.index("SL")]
        self.assertFalse(side["active"])
        self.assertIsNotNone(side["peak_dbfs"])
        self.assertFalse([text for text in messages if "select=" in text])

    def test_selecting_the_masters_own_layout_changes_nothing(self):
        signals = {name: _tone(name) for name in SEVEN_ONE}
        master = self.master("full", signals)
        output, manifest, messages = self.select(master, "full.flac", "7.1", bits=16)

        self.assertEqual(output.layout, "7.1")
        self.assert_channels_are_the_masters(output, manifest, master, SEVEN_ONE)
        self.assertEqual(
            manifest["output"]["select"],
            {"requested": "7.1", "applied": True, "blocked_by": []},
        )
        self.assertEqual(messages, [])

    def test_split_outputs_decide_on_their_own_program(self):
        """A rear effect in the second section keeps only that file wide."""
        signals = {
            "FL": "%s+%s" % (_tone("FL", start=0.1, stop=0.3),
                             _tone("FL", start=0.9, stop=1.1)),
            "FR": "%s+%s" % (_tone("FR", start=0.1, stop=0.3),
                             _tone("FR", start=0.9, stop=1.1)),
            "BR": _tone("BR", start=0.95, stop=1.0),
        }
        master = self.master("parts", signals)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            first, second = process(
                master, self.work / "parts.flac",
                contracts.PostOptions(select="stereo", split=True, split_gap_s=0.4,
                                      bits=16), {},
            )
        self.assertEqual((first.layout, second.layout), ("stereo", "7.1"))
        with Path(second.manifest_path).open("r", encoding="utf-8") as stream:
            self.assertEqual(json.load(stream)["output"]["select"]["blocked_by"], ["BR"])

    def test_layout_that_is_not_part_of_the_master_is_refused(self):
        back = self.master(
            "back", {name: _tone(name) for name in ("FL", "FR")}, layout="5.1")
        cases = (
            (back, "5.1(side)", "SL"),     # the master has BL/BR, not SL/SR
            (back, "7.1", "SL"),           # wider than the master
            (self.master("two", {"FL": _tone("FL")}, layout="stereo"), "mono", "FC"),
        )
        for master, layout, missing in cases:
            with self.subTest(layout=layout):
                with self.assertRaises(contracts.UsageError) as raised:
                    process(master, self.work / "refused.flac",
                            contracts.PostOptions(select=layout), {})
                self.assertIn(layout, str(raised.exception))
                self.assertIn(missing, str(raised.exception))
                self.assertEqual(list(self.work.glob("refused*")), [])

    def test_select_excludes_fold_downmix_and_unknown_layouts(self):
        master = self.master("mix", {"FL": _tone("FL"), "FR": _tone("FR")})
        for options in ({"select": "stereo", "fold": True},
                        {"select": "stereo", "downmix": "stereo"},
                        {"select": "9.9"}):
            with self.subTest(**options):
                with self.assertRaises(contracts.UsageError):
                    process(master, self.work / "refused.flac",
                            contracts.PostOptions(**options), {})
                self.assertEqual(list(self.work.glob("refused*")), [])

    def test_no_selection_is_recorded_as_null(self):
        master = self.master("plain", {"FL": _tone("FL"), "FR": _tone("FR")})
        [output] = process(master, self.work / "plain.flac",
                           contracts.PostOptions(bits=16), {})
        self.assertEqual(output.layout, "7.1")
        with Path(output.manifest_path).open("r", encoding="utf-8") as stream:
            manifest = json.load(stream)
        self.assertIn("select", manifest["output"])
        self.assertIsNone(manifest["output"]["select"])


if __name__ == "__main__":
    unittest.main()
