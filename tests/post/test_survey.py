"""Boundary exactness and cost of the block-wise survey in afd.post.scan.

The survey decides from whole blocks where it has to look at single samples.
These tests pin what that shortcut must never change: every boundary equals
the one a plain sample-by-sample reading of the definition gives, and the
amount of Python work per sample stays negligible however long the file is.
Signals are synthesized with ffmpeg lavfi under the test scratch directory (see
``tests/scratch.py``).
"""
from __future__ import annotations

import array
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import afd.post.scan as scan_module
from afd.post.scan import scan, survey
from tests.scratch import scratch_root

SCRATCH = scratch_root("post-scan")
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
HAVE_TOOLS = bool(FFMPEG and FFPROBE)

BLOCK = scan_module._BLOCK_FRAMES
PACKAGE_DIR = str(Path(scan_module.__file__).resolve().parent)


def _gate(start, stop):
    return "gte(n\\,%d)*lt(n\\,%d)" % (start, stop)


def _render(path, expressions, rate, frames, layout=None, codec="pcm_f32le"):
    graph = "aevalsrc=exprs=%s:s=%d" % ("|".join(expressions), rate)
    if layout is not None:
        graph += ":c=%s" % layout
    subprocess.run(
        [
            FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", graph,
            "-af", "atrim=end_sample=%d" % frames,
            "-c:a", codec, str(path),
        ],
        check=True,
    )
    return path


def _noise(path, seconds, lead_s, tail_s, rate=48000, pauses=()):
    """7.1 file of eight independent noise channels between two silences.

    The file holds exactly `seconds * rate` frames; `pauses` are
    (start_s, stop_s) spans, relative to the file, that are muted.
    """
    command = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    for channel in range(8):
        command += [
            "-f", "lavfi", "-i",
            "anoisesrc=c=pink:r=%d:a=0.%d:seed=%d" % (rate, channel + 2, channel + 11),
        ]
    chain = (
        "%sjoin=inputs=8:channel_layout=7.1,atrim=end_sample=%d,"
        "adelay=delays=%d:all=1,apad=whole_len=%d"
        % ("".join("[%d:a]" % channel for channel in range(8)),
           round((seconds - lead_s - tail_s) * rate), int(lead_s * 1000),
           round(seconds * rate))
    )
    for start, stop in pauses:
        chain += ",volume=volume=0:enable='between(t,%s,%s)'" % (start, stop)
    command += ["-filter_complex", chain + "[out]", "-map", "[out]",
                "-c:a", "pcm_f32le", str(path)]
    subprocess.run(command, check=True)
    return path


def _decode(path):
    """Interleaved float64 samples of the first audio stream."""
    data = subprocess.run(
        [
            FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(path), "-map", "0:a:0",
            "-f", "f64le", "-c:a", "pcm_f64le", "pipe:1",
        ],
        check=True, stdout=subprocess.PIPE,
    ).stdout
    samples = array.array("d")
    samples.frombytes(data)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _reference(samples, channels, threshold_db, min_silence, gap):
    """Program bounds straight from the definition, one frame at a time.

    `min_silence` and `gap` are in frames. Returns (frames, trim_start,
    trim_end, sections) like `Survey` reports them.
    """
    linear = 10.0 ** (threshold_db / 20.0)
    frames = len(samples) // channels
    loud = [
        index // channels
        for index, value in enumerate(samples)
        if value >= linear or value <= -linear
    ]
    if not loud:
        return frames, 0, 0, ()
    first, last = loud[0], loud[-1]
    trim_start = first if first >= min_silence else 0
    trim_end = last + 1 if frames - (last + 1) >= min_silence else frames
    sections = []
    begin = trim_start
    previous = first
    for frame in loud:
        if frame - previous - 1 >= max(gap, 1):
            sections.append((begin, previous + 1))
            begin = frame
        previous = frame
    sections.append((begin, trim_end))
    return frames, trim_start, trim_end, tuple(sections)


def _count_package_lines(function):
    """Run `function` and count the Python lines executed inside afd.post."""
    executed = [0]

    def local(frame, event, argument):
        if event == "line":
            executed[0] += 1
        return local

    def tracer(frame, event, argument):
        if frame.f_code.co_filename.startswith(PACKAGE_DIR):
            return local
        return None

    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        result = function()
    finally:
        sys.settrace(previous)
    return result, executed[0]


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class SurveyTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="survey-", dir=str(SCRATCH)))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def bounds(self, path, **options):
        found = survey(path, **options)
        return found.frames, found.trim_start, found.trim_end, found.sections


class BoundaryTests(SurveyTestCase):
    RATE = 8000

    def render(self, name, expressions, frames, layout=None, codec="pcm_f32le"):
        return _render(self.root / name, expressions, self.RATE, frames, layout, codec)

    def test_one_sample_click_is_found_wherever_it_falls_in_a_block(self):
        frames = 3 * BLOCK
        for position in (0, 1, BLOCK - 1, BLOCK, BLOCK + 1, 2 * BLOCK - 1,
                         frames - 2, frames - 1):
            with self.subTest(position=position):
                path = self.render("click.wav", ["0.5*eq(n\\,%d)" % position, "0"], frames)
                found = scan(path, min_silence_s=0.0)
                self.assertEqual(found.frames, frames)
                self.assertEqual(found.sections, ((position, position + 1),))
                self.assertEqual((found.trim_start, found.trim_end),
                                 (position, position + 1))
                self.assertEqual(found.analysis.effective_layout, "FL")
                self.assertAlmostEqual(found.analysis.channels[0].peak_dbfs,
                                       -6.0206, delta=0.001)

    def test_program_touching_the_first_and_the_last_sample_is_kept_whole(self):
        frames = 2 * BLOCK + 100
        cases = {
            "from the first sample": (0, BLOCK + 7),
            "to the last sample": (BLOCK - 7, frames),
            "the whole file": (0, frames),
        }
        for name, (start, stop) in cases.items():
            with self.subTest(name):
                path = self.render("touch.wav", ["0.25*" + _gate(start, stop)], frames)
                self.assertEqual(
                    self.bounds(path, min_silence_s=0.0),
                    (frames, start, stop, ((start, stop),)),
                )

    def test_edge_silence_is_trimmed_from_exactly_min_silence(self):
        # 0.2 s at 8 kHz is 1600 frames; the program sits across a block edge.
        program = (BLOCK - 300, BLOCK + 300)
        for lead, trimmed in ((1599, False), (1600, True), (1601, True)):
            with self.subTest(lead=lead):
                shift = lead - program[0]
                start, stop = program[0] + shift, program[1] + shift
                frames = stop + lead
                path = self.render("edge.wav", ["0.25*" + _gate(start, stop)], frames)
                expected = (start, stop) if trimmed else (0, frames)
                self.assertEqual(
                    self.bounds(path, min_silence_s=0.2),
                    (frames, expected[0], expected[1], (expected,)),
                )

    def test_sections_split_from_exactly_the_gap_length(self):
        # 1.1 s at 8 kHz is 8800 frames: longer than two blocks, so the search
        # runs on full-size blocks and each gap swallows one or two of them.
        gap = 8800
        first_end = BLOCK + 123
        for length, split in ((gap - 1, False), (gap, True), (gap + 1, True)):
            with self.subTest(length=length):
                second_start = first_end + length
                frames = second_start + 500
                expression = "0.25*(%s+%s)" % (
                    _gate(10, first_end), _gate(second_start, frames))
                path = self.render("gap.wav", [expression, "0"], frames)
                if split:
                    expected = ((10, first_end), (second_start, frames))
                else:
                    expected = ((10, frames),)
                self.assertEqual(
                    self.bounds(path, min_silence_s=0.0, split_gap_s=1.1),
                    (frames, 10, frames, expected),
                )

    def test_gap_reaching_into_both_neighbour_blocks_is_measured_whole(self):
        """The longest run around one silent block: a loud frame opens the
        block before it and another closes the block after it."""
        first_end = BLOCK + 1
        second_start = 4 * BLOCK - 1
        length = second_start - first_end
        self.assertEqual(length, 3 * BLOCK - 2)
        frames = 4 * BLOCK + 300
        expression = "0.25*(%s+%s)" % (
            _gate(BLOCK - 5, first_end), _gate(second_start, frames))
        path = self.render("widest.wav", [expression], frames)
        for gap, split in ((length, True), (length + 1, False)):
            with self.subTest(gap=gap):
                if split:
                    expected = ((BLOCK - 5, first_end), (second_start, frames))
                else:
                    expected = ((BLOCK - 5, frames),)
                self.assertEqual(
                    self.bounds(path, min_silence_s=0.0, split_gap_s=gap / self.RATE),
                    (frames, BLOCK - 5, frames, expected),
                )

    def test_single_active_channel_among_eight_bounds_the_program(self):
        frames = 4 * BLOCK
        start, stop = BLOCK + 5, 3 * BLOCK - 5
        for channel in range(8):
            with self.subTest(channel=channel):
                expressions = ["0"] * 8
                expressions[channel] = "0.001*" + _gate(start, stop)
                path = self.render("lone.wav", expressions, frames, layout="7.1")
                found = scan(path)
                self.assertEqual((found.trim_start, found.trim_end), (start, stop))
                self.assertEqual(
                    [item.active for item in found.analysis.channels],
                    [index == channel for index in range(8)],
                )

    def test_threshold_is_compared_with_the_exact_sample_value(self):
        # Decoded as binary32, 0.0001 is just below 10**(-80/20) and
        # 0.00010001 just above: only the second burst is program.
        frames = 3 * BLOCK
        below = "0.0001*" + _gate(100, BLOCK)
        above = "0.00010001*" + _gate(BLOCK + 50, 2 * BLOCK + 50)
        path = self.render("threshold.wav", ["%s+%s" % (below, above)], frames)
        self.assertEqual(
            self.bounds(path, min_silence_s=0.0),
            (frames, BLOCK + 50, 2 * BLOCK + 50, ((BLOCK + 50, 2 * BLOCK + 50),)),
        )

    def test_random_programs_match_the_sample_by_sample_reference(self):
        """Bursts and gaps sized around block and gap lengths, any channel."""
        channels = 8
        options = (
            {"min_silence_s": 0.2, "split_gap_s": 1.1},      # full-size blocks
            {"min_silence_s": 0.2, "split_gap_s": 0.05},     # 200-frame blocks
            {"min_silence_s": 0.0, "split_gap_s": 0.0005},   # 2-frame blocks
            {"min_silence_s": 0.0, "split_gap_s": 0.0},      # every silent frame splits
        )
        marks = (1, 2, 199, 200, 201, 400, 1599, 1600, 1601, BLOCK - 1, BLOCK,
                 BLOCK + 1, 2 * BLOCK - 1, 2 * BLOCK, 8799, 8800, 8801, 3 * BLOCK)
        levels = ("0.5", "0.001", "0.00010001", "0.0001", "-0.3", "1.5")
        for seed in range(4):
            source = random.Random(seed)
            terms = [[] for _ in range(channels)]
            cursor = source.choice((0,) + marks)
            for _ in range(source.randint(3, 7)):
                length = source.choice(marks + (source.randint(1, 6000),))
                chosen = source.sample(range(channels), source.choice((1, 1, 2, 8)))
                for channel in chosen:
                    # Stagger the channels so the earliest and the latest loud
                    # sample of a burst belong to different channels.
                    offset = source.randint(0, min(40, length - 1))
                    terms[channel].append(
                        "%s*%s" % (source.choice(levels),
                                   _gate(cursor + offset, cursor + length))
                    )
                cursor += length + source.choice(marks + (source.randint(1, 20000),))
            frames = cursor - source.choice((0, 1, 1599, 1600, 1601, 5000)) + 5000
            expressions = ["+".join(items) if items else "0" for items in terms]
            path = self.render("random-%d.wav" % seed, expressions, frames, layout="7.1")
            samples = _decode(path)
            for chosen in options:
                with self.subTest(seed=seed, **chosen):
                    expected = _reference(
                        samples, channels, -80.0,
                        round(chosen["min_silence_s"] * self.RATE),
                        round(chosen["split_gap_s"] * self.RATE),
                    )
                    self.assertEqual(self.bounds(path, **chosen), expected)

            with self.subTest(seed=seed, check="channel statistics"):
                found = scan(path)
                peaks = [max(max(samples[c::channels]), -min(samples[c::channels]))
                         for c in range(channels)]
                for item, peak in zip(found.analysis.channels, peaks):
                    self.assertEqual(item.active, peak >= 1e-4, item.name)
                    self.assertEqual(item.peak_dbfs is None, peak == 0.0, item.name)
                    if peak:
                        self.assertAlmostEqual(10.0 ** (item.peak_dbfs / 20.0), peak,
                                               delta=peak * 1e-12)
                self.assertEqual(
                    found.over_full_scale, sum(1 for value in samples if abs(value) > 1.0)
                )

    def test_integer_master_boundaries_match_the_reference(self):
        """16-bit and 24-bit PCM take the binary32 and the binary64 reader."""
        frames = 3 * BLOCK
        expression = "0.3*(%s+%s)+0.00005*%s" % (
            _gate(BLOCK - 1, BLOCK + 1), _gate(2 * BLOCK + 9, 2 * BLOCK + 10),
            _gate(0, frames),
        )
        for codec in ("pcm_s16le", "pcm_s24le"):
            with self.subTest(codec=codec):
                path = self.render("integer.wav", [expression, "0"], frames, codec=codec)
                expected = _reference(_decode(path), 2, -80.0, 0, 16000)
                self.assertEqual(expected[1:3], (BLOCK - 1, 2 * BLOCK + 10))
                self.assertEqual(self.bounds(path, min_silence_s=0.0), expected)


class MeasureTests(SurveyTestCase):
    def test_every_section_gets_its_own_statistics_in_order(self):
        """More sections than one ffmpeg graph measures, each a different level."""
        rate = 8000
        count = scan_module._RANGE_BATCH + 3
        terms = []
        for index in range(count):
            start = 500 + index * 3000
            terms.append("%.3f*%s" % (0.02 * (index + 1), _gate(start, start + 1000)))
        frames = 500 + count * 3000
        # The offset keeps every gated sample above the threshold.
        tone = "(0.5+0.4*sin(2*PI*440*n/%d))*(%s)" % (rate, "+".join(terms))
        path = _render(self.root / "many.wav", [tone, "0.5*(%s)" % tone], rate, frames)

        options = {"min_silence_s": 0.0, "split_gap_s": 0.2}
        found = survey(path, **options)
        self.assertEqual(
            found.sections,
            tuple((500 + index * 3000, 1500 + index * 3000) for index in range(count)),
        )
        together = found.measure(found.sections)
        for index, ((start, stop), measured) in enumerate(zip(found.sections, together)):
            with self.subTest(section=index):
                alone = scan(path, start_sample=start, end_sample=stop, **options)
                self.assertEqual(measured.analysis, alone.analysis)
                self.assertEqual(measured.sections, ((0, 1000),))
                level = 0.02 * (index + 1)
                left = measured.analysis.channels[0]
                self.assertAlmostEqual(
                    10.0 ** (left.peak_dbfs / 20.0), 0.9 * level, delta=0.01 * level)
                self.assertAlmostEqual(
                    10.0 ** (left.rms_dbfs / 20.0), 0.5745 * level, delta=0.01 * level)
                self.assertEqual(measured.analysis.duplicates, (("FL", "FR"),))

    def test_range_not_on_a_surveyed_boundary_is_refused(self):
        path = _render(self.root / "plain.wav", ["0.25*" + _gate(100, 900)], 8000, 1000)
        found = survey(path, min_silence_s=0.0)
        self.assertEqual((found.trim_start, found.trim_end), (100, 900))
        with self.assertRaises(ValueError):
            found.measure(((101, 900),))

    def test_sums_without_the_ffmpeg_product_filters_agree(self):
        """An ffmpeg lacking amultiply/aintegral yields the same analysis."""
        rate = 8000
        tone = "(0.2+0.1*sin(2*PI*500.25*n/%d))*%s" % (rate, _gate(2000, 10000))
        other = "0.3*sin(2*PI*333*n/%d)*%s" % (rate, _gate(2500, 9000))
        for codec in ("pcm_f32le", "pcm_s16le"):
            with self.subTest(codec=codec):
                path = _render(
                    self.root / "sums.wav", [tone, "0.3*(%s)" % tone, other, "0"],
                    rate, 12000, layout="4.0", codec=codec,
                )
                graph = scan(path).analysis
                with mock.patch.object(scan_module, "_has_sum_filters", return_value=False):
                    plain = scan(path).analysis
                self.assertEqual(graph.duplicates, (("FL", "FR"),))
                self.assertEqual(plain.duplicates, graph.duplicates)
                self.assertEqual(plain.loudness, graph.loudness)
                self.assertEqual(plain.sections, graph.sections)
                for ours, theirs in zip(graph.channels, plain.channels):
                    self.assertEqual(ours.peak_dbfs, theirs.peak_dbfs)
                    self.assertEqual(ours.active, theirs.active)
                    if ours.rms_dbfs is None:
                        self.assertIsNone(theirs.rms_dbfs)
                    else:
                        self.assertAlmostEqual(ours.rms_dbfs, theirs.rms_dbfs, delta=1e-9)
                    self.assertAlmostEqual(ours.energy_share, theirs.energy_share,
                                           delta=1e-12)

    def test_low_level_channels_with_different_zero_patterns_are_not_duplicates(self):
        """One-LSB patterns fit the integer rounding allowance of the duplicate
        rule; only their zero patterns tell copies from unrelated channels."""
        lsb = "(1/32768)"
        odd = "%s*mod(n\\,2)" % lsb
        most = "%s*gt(mod(n\\,4)\\,0)" % lsb
        frames = 2 * BLOCK + 17
        copies = _render(self.root / "lsb-copy.wav", [odd, odd], 8000, frames,
                         codec="pcm_s16le")
        self.assertEqual(scan(copies).analysis.duplicates, (("FL", "FR"),))
        unrelated = _render(self.root / "lsb-other.wav", [odd, most], 8000, frames,
                            codec="pcm_s16le")
        self.assertEqual(scan(unrelated).analysis.duplicates, ())
        # A steady one-LSB level against a copy that is digital silence for
        # exactly one block: no zero on one side, nothing but zeros on the other.
        dropout = "%s*(1-%s)" % (lsb, _gate(BLOCK, 2 * BLOCK))
        interrupted = _render(self.root / "lsb-dropout.wav", [lsb, dropout], 8000,
                              frames, codec="pcm_s16le")
        self.assertEqual(scan(interrupted).analysis.duplicates, ())


class CostTests(SurveyTestCase):
    """The slow implementation walked every sample in Python; these fail on it
    without measuring time."""

    def test_python_work_per_sample_is_negligible_and_flat(self):
        short = _noise(self.root / "cost-20.wav", 20, 1.0, 1.0)
        long = _noise(self.root / "cost-80.wav", 80, 1.0, 1.0)
        lines = {}
        for name, path, seconds in (("short", short, 20), ("long", long, 80)):
            found, lines[name] = _count_package_lines(lambda: scan(path))
            self.assertEqual(found.frames, seconds * 48000)
            self.assertEqual(found.sections, ((48000, (seconds - 1) * 48000),))
            samples = found.frames * 8
            # A sample loop costs several lines per sample; whole-block calls
            # cost a few dozen lines per 4096 frames.
            self.assertLess(lines[name], samples / 50.0,
                            "%d lines for %d samples" % (lines[name], samples))
        blocks = 60 * 48000 // BLOCK
        self.assertLess(lines["long"] - lines["short"], blocks * 8 * 30)

    def test_samples_searched_one_by_one_depend_on_boundaries_not_on_length(self):
        def searched(path, **options):
            sizes = []
            first, last = scan_module._first_loud_frame, scan_module._last_loud_frame

            def spy(original):
                def call(samples, channels, linear):
                    sizes.append(len(samples))
                    return original(samples, channels, linear)
                return call

            with mock.patch.object(scan_module, "_first_loud_frame", spy(first)), \
                    mock.patch.object(scan_module, "_last_loud_frame", spy(last)):
                found = survey(path, **options)
            self.assertTrue(all(size <= BLOCK * 8 for size in sizes), sizes)
            return found, len(sizes)

        one_block = BLOCK * 8
        short, calls = searched(_noise(self.root / "search-10.wav", 10, 1.0, 1.0))
        self.assertEqual(calls, 2)
        long, calls = searched(_noise(self.root / "search-60.wav", 60, 1.0, 1.0))
        self.assertEqual(calls, 2, "a longer program must not search more blocks")
        self.assertEqual(long.sections, ((48000, 59 * 48000),))

        # Pauses shorter than the gap never reach the sample search; a pause
        # that separates two sections costs one block on each side.
        pauses = [(start, start + 0.5) for start in range(5, 50, 5)]
        dotted, calls = searched(
            _noise(self.root / "search-pauses.wav", 60, 1.0, 1.0, pauses=pauses))
        self.assertEqual(calls, 2)
        self.assertEqual(len(dotted.sections), 1)
        split, calls = searched(
            _noise(self.root / "search-split.wav", 60, 1.0, 1.0,
                   pauses=[(20, 23), (40, 43)]))
        self.assertEqual(len(split.sections), 3)
        self.assertEqual(calls, 2 + 2 * 2)
        self.assertLessEqual(calls * one_block, 6 * one_block)


if __name__ == "__main__":
    unittest.main()
