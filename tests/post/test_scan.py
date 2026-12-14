"""Focused tests for afd.post.scan against real ffmpeg lavfi sources.

Every fixture is generated on the fly under /fast/scratch/afdlp/post/scan;
nothing is stored in the repository and no test reads implementation text.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import afd.post.scan as scan_module
from afd.contracts import CaptureFailed, MissingDependency, UsageError
from afd.post.scan import probe, scan

SCRATCH = Path("/fast/scratch/afdlp/post/scan")
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
HAVE_TOOLS = bool(FFMPEG and FFPROBE)


def _gate(*ranges):
    """Aevalsrc expression that is one inside each [start, stop) sample range."""
    terms = ["gte(n\\,%d)*lt(n\\,%d)" % (start, stop) for start, stop in ranges]
    return "+".join(terms) if terms else "0"


def _scaled(expression, gain):
    return "(%s)*%s" % (expression, gain)


def _render(path, expressions, rate, duration, layout=None, codec="pcm_f32le"):
    graph = "aevalsrc=exprs=%s:s=%d:d=%s" % ("|".join(expressions), rate, duration)
    if layout is not None:
        graph += ":c=%s" % layout
    command = [
        FFMPEG,
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-f", "lavfi",
        "-i", graph,
        "-c:a", codec,
        str(path),
    ]
    subprocess.run(command, check=True)
    return path


class ScanArgumentTests(unittest.TestCase):
    def test_rejects_nonnegative_violations(self):
        unused = Path("unused.wav")
        cases = (
            {"start_sample": -1},
            {"start_sample": 1.5},
            {"end_sample": -1},
            {"end_sample": 10, "start_sample": 11},
            {"min_silence_s": -0.1},
            {"split_gap_s": -1.0},
            {"threshold_db": float("nan")},
            {"threshold_db": float("inf")},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(UsageError):
                    scan(unused, **kwargs)


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and ffprobe are required")
class ScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        cls.root = Path(tempfile.mkdtemp(prefix="scan-", dir=str(SCRATCH)))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def render(self, name, expressions, rate, duration, layout=None, codec="pcm_f32le"):
        return _render(self.root / name, expressions, rate, duration, layout, codec)

    def test_probe_reports_declared_stream(self):
        path = self.render("probe.wav", ["0", "0"], 48000, "1.0")
        info = probe(path)
        self.assertEqual(info.path, path)
        self.assertEqual(info.rate, 48000)
        self.assertEqual(info.channels, ("FL", "FR"))
        self.assertEqual(info.layout, "stereo")
        self.assertEqual(info.sample_fmt, "flt")
        self.assertEqual(info.bits, 32)
        self.assertTrue(info.is_float)
        self.assertEqual(info.declared_frames, 48000)

        packed = self.render(
            "probe-s16.wav", ["0"], 8000, "0.25", codec="pcm_s16le"
        )
        packed_info = probe(packed)
        self.assertEqual(packed_info.channels, ("FC",))
        self.assertEqual(packed_info.layout, "mono")
        self.assertEqual(packed_info.sample_fmt, "s16")
        self.assertEqual(packed_info.bits, 16)
        self.assertFalse(packed_info.is_float)
        self.assertEqual(packed_info.declared_frames, 2000)

    def test_fragmented_stdout_reads_keep_exact_positions(self):
        program = _gate((12000, 36000))
        path = self.render(
            "fragmented.wav",
            [_scaled(program, "0.5"), _scaled(program, "0.25")],
            48000,
            "1.0",
        )
        expected = scan(path)
        with mock.patch.object(scan_module, "_STDOUT_CHUNK", 997):
            fragmented = scan(path)
        self.assertEqual(fragmented.frames, expected.frames)
        self.assertEqual(fragmented.trim_start, expected.trim_start)
        self.assertEqual(fragmented.trim_end, expected.trim_end)
        self.assertEqual(fragmented.sections, expected.sections)
        self.assertEqual(fragmented.over_full_scale, expected.over_full_scale)
        self.assertEqual(
            tuple(item.peak_dbfs for item in fragmented.analysis.channels),
            tuple(item.peak_dbfs for item in expected.analysis.channels),
        )
        self.assertEqual(
            fragmented.analysis.duplicates, expected.analysis.duplicates
        )

    def test_exact_leading_and_trailing_trim(self):
        program = _gate((12000, 36000))
        path = self.render(
            "edges.wav",
            [_scaled(program, "0.5"), _scaled(program, "0.25")],
            48000,
            "1.0",
        )
        result = scan(path)
        self.assertEqual(result.frames, 48000)
        self.assertEqual(result.trim_start, 12000)
        self.assertEqual(result.trim_end, 36000)
        self.assertEqual(result.sections, ((12000, 36000),))
        self.assertEqual(result.over_full_scale, 0)

        analysis = result.analysis
        self.assertEqual(analysis.duration_s, 1.0)
        self.assertEqual(analysis.layout, "stereo")
        self.assertEqual(analysis.effective_layout, "stereo")
        self.assertEqual(analysis.leading_silence_s, 0.25)
        self.assertEqual(analysis.trailing_silence_s, 0.25)
        self.assertEqual(analysis.sections, ((0.25, 0.75),))
        self.assertAlmostEqual(analysis.channels[0].peak_dbfs, -6.0206, delta=0.01)
        self.assertAlmostEqual(analysis.channels[1].peak_dbfs, -12.0412, delta=0.01)
        self.assertEqual(analysis.channels[0].energy_share, 0.8)
        self.assertEqual(analysis.channels[1].energy_share, 0.2)
        self.assertIsNotNone(analysis.loudness.integrated_lufs)
        self.assertIsNotNone(analysis.loudness.true_peak_dbtp)

    def test_lfe_only_activity(self):
        program = _gate((12000, 36000))
        path = self.render(
            "lfe.wav",
            ["0", "0", "0", _scaled(program, "0.5"), "0", "0"],
            48000,
            "1.0",
            layout="5.1",
        )
        info = probe(path)
        self.assertEqual(info.layout, "5.1")
        self.assertEqual(info.channels, ("FL", "FR", "FC", "LFE", "BL", "BR"))

        result = scan(path)
        self.assertEqual(result.frames, 48000)
        self.assertEqual(result.trim_start, 12000)
        self.assertEqual(result.trim_end, 36000)
        self.assertEqual(result.sections, ((12000, 36000),))
        self.assertEqual(result.analysis.effective_layout, "LFE")
        self.assertEqual(result.analysis.duplicates, ())
        stats = {item.name: item for item in result.analysis.channels}
        self.assertEqual(set(stats), set(info.channels))
        self.assertTrue(stats["LFE"].active)
        self.assertAlmostEqual(stats["LFE"].peak_dbfs, -6.0206, delta=0.01)
        self.assertEqual(stats["LFE"].energy_share, 1.0)
        for name in ("FL", "FR", "FC", "BL", "BR"):
            self.assertFalse(stats[name].active)
            self.assertIsNone(stats[name].peak_dbfs)
            self.assertIsNone(stats[name].rms_dbfs)
            self.assertEqual(stats[name].energy_share, 0.0)

    def test_short_edge_runs_belong_to_program(self):
        program = _gate((200, 2000), (2200, 3700))
        path = self.render(
            "short-edges.wav",
            [_scaled(program, "0.5"), _scaled(program, "0.5")],
            8000,
            "0.5",
        )
        result = scan(path)
        self.assertEqual(result.frames, 4000)
        self.assertEqual(result.trim_start, 0)
        self.assertEqual(result.trim_end, 4000)
        self.assertEqual(result.sections, ((0, 4000),))
        self.assertEqual(result.analysis.leading_silence_s, 0.0)
        self.assertEqual(result.analysis.trailing_silence_s, 0.0)
        self.assertEqual(result.analysis.sections, ((0.0, 0.5),))

    def test_edge_silence_equal_to_min_is_trimmed(self):
        program = _gate((1600, 2400))
        path = self.render(
            "equal-edges.wav",
            [_scaled(program, "0.5"), _scaled(program, "0.5")],
            8000,
            "0.5",
        )
        result = scan(path)
        self.assertEqual(result.frames, 4000)
        self.assertEqual(result.trim_start, 1600)
        self.assertEqual(result.trim_end, 2400)
        self.assertEqual(result.sections, ((1600, 2400),))
        self.assertEqual(result.analysis.leading_silence_s, 0.2)
        self.assertEqual(result.analysis.trailing_silence_s, 0.2)
        self.assertEqual(result.analysis.sections, ((0.2, 0.3),))

    def test_three_sections_and_selected_range(self):
        program = _gate((2000, 4000), (6000, 8000), (10000, 12000))
        path = self.render(
            "sections.wav",
            [_scaled(program, "0.5"), _scaled(program, "0.5")],
            8000,
            "1.75",
        )
        result = scan(path, split_gap_s=0.25)
        self.assertEqual(result.frames, 14000)
        self.assertEqual(result.trim_start, 2000)
        self.assertEqual(result.trim_end, 12000)
        self.assertEqual(
            result.sections, ((2000, 4000), (6000, 8000), (10000, 12000))
        )
        self.assertEqual(result.analysis.duration_s, 1.75)
        self.assertEqual(result.analysis.leading_silence_s, 0.25)
        self.assertEqual(result.analysis.trailing_silence_s, 0.25)
        self.assertEqual(
            result.analysis.sections,
            ((0.25, 0.5), (0.75, 1.0), (1.25, 1.5)),
        )

        selected = scan(
            path, split_gap_s=0.25, start_sample=4000, end_sample=12000
        )
        self.assertEqual(selected.frames, 8000)
        self.assertEqual(selected.trim_start, 2000)
        self.assertEqual(selected.trim_end, 8000)
        self.assertEqual(selected.sections, ((2000, 4000), (6000, 8000)))
        self.assertEqual(selected.analysis.duration_s, 1.0)
        self.assertEqual(selected.analysis.leading_silence_s, 0.25)
        self.assertEqual(selected.analysis.trailing_silence_s, 0.0)
        self.assertEqual(
            selected.analysis.sections, ((0.25, 0.5), (0.75, 1.0))
        )

    def test_per_channel_tones_are_attributed(self):
        path = self.render(
            "tones.wav",
            [
                "0.5*sin(2*PI*440*n/48000)",
                "0.25*sin(2*PI*660*n/48000)",
            ],
            48000,
            "0.5",
        )
        result = scan(path)
        self.assertEqual(result.frames, 24000)
        self.assertEqual(result.sections, ((0, 24000),))
        analysis = result.analysis
        left, right = analysis.channels
        self.assertEqual(left.name, "FL")
        self.assertEqual(right.name, "FR")
        self.assertTrue(left.active)
        self.assertTrue(right.active)
        self.assertAlmostEqual(left.peak_dbfs, -6.0206, delta=0.05)
        self.assertAlmostEqual(right.peak_dbfs, -12.0412, delta=0.05)
        self.assertAlmostEqual(left.energy_share, 0.8, delta=0.001)
        self.assertAlmostEqual(right.energy_share, 0.2, delta=0.001)
        self.assertEqual(analysis.effective_layout, "stereo")
        self.assertEqual(analysis.duplicates, ())

    def test_duplicate_detection(self):
        tone = "0.4*sin(2*PI*440*n/48000)"
        dual = self.render("dual.wav", [tone, tone], 48000, "0.5")
        self.assertEqual(scan(dual).analysis.duplicates, (("FL", "FR"),))

        gain = self.render("gain.wav", [tone, _scaled(tone, "0.3")], 48000, "0.5")
        self.assertEqual(scan(gain).analysis.duplicates, (("FL", "FR"),))

        packed_tone = "0.2+0.1*sin(2*PI*500.25*n/8000)"
        packed = self.render(
            "gain-s16.wav",
            [packed_tone, _scaled(packed_tone, "0.3")],
            8000,
            "0.5",
            codec="pcm_s16le",
        )
        self.assertEqual(scan(packed).analysis.duplicates, (("FL", "FR"),))

        distinct = self.render(
            "distinct.wav",
            [
                "0.4*sin(2*PI*440*n/48000)",
                "0.4*sin(2*PI*660*n/48000)",
            ],
            48000,
            "0.5",
        )
        self.assertEqual(scan(distinct).analysis.duplicates, ())

    def test_over_full_scale_counts_channel_samples(self):
        expression = "((gte(n\\,0)*lt(n\\,500))*1.5+(gte(n\\,500)*lt(n\\,1000))*1.0)"
        path = self.render("over.wav", [expression, "0.5"], 8000, "0.125")
        result = scan(path)
        self.assertEqual(result.frames, 1000)
        self.assertEqual(result.over_full_scale, 500)
        self.assertGreater(result.analysis.channels[0].peak_dbfs, 3.0)
        self.assertAlmostEqual(
            result.analysis.channels[1].peak_dbfs, -6.0206, delta=0.01
        )

    def test_all_silent_scan_has_no_program(self):
        path = self.render("silent.wav", ["0", "0"], 8000, "0.5")
        result = scan(path)
        self.assertEqual(result.frames, 4000)
        self.assertEqual(result.trim_start, 0)
        self.assertEqual(result.trim_end, 0)
        self.assertEqual(result.sections, ())
        self.assertEqual(result.over_full_scale, 0)
        self.assertEqual(result.analysis.duration_s, 0.5)
        self.assertEqual(result.analysis.leading_silence_s, 0.5)
        self.assertEqual(result.analysis.trailing_silence_s, 0.5)
        self.assertEqual(result.analysis.effective_layout, "")
        self.assertEqual(result.analysis.sections, ())
        self.assertEqual(result.analysis.duplicates, ())
        self.assertIsNone(result.analysis.loudness.integrated_lufs)
        self.assertIsNone(result.analysis.loudness.range_lu)
        self.assertIsNone(result.analysis.loudness.true_peak_dbtp)
        for item in result.analysis.channels:
            self.assertIsNone(item.peak_dbfs)
            self.assertIsNone(item.rms_dbfs)
            self.assertFalse(item.active)
            self.assertEqual(item.energy_share, 0.0)

        empty = scan(path, start_sample=4000, end_sample=4000)
        self.assertEqual(empty.frames, 0)
        self.assertEqual(empty.trim_start, 0)
        self.assertEqual(empty.trim_end, 0)
        self.assertEqual(empty.sections, ())
        self.assertEqual(empty.analysis.duration_s, 0.0)
        self.assertEqual(empty.analysis.leading_silence_s, 0.0)
        self.assertEqual(empty.analysis.trailing_silence_s, 0.0)
        self.assertIsNone(empty.analysis.loudness.integrated_lufs)

    def test_unreadable_media_raises_capture_failed(self):
        with self.assertRaises(CaptureFailed):
            probe(self.root / "does-not-exist.wav")

    def test_absent_tool_raises_missing_dependency(self):
        absent = str(self.root / "no-such-ffprobe")
        with mock.patch.dict(os.environ, {"AFD_FFPROBE": absent}):
            with self.assertRaises(MissingDependency):
                probe(self.root / "does-not-exist.wav")
