"""The recorder pipeline with the real ffmpeg and no audio server.

A feeder stands in for parec and delivers known PCM, so these tests show what ffmpeg itself
does to the samples and whether ffmpeg reads the master afd wrote. They run for the ffmpeg on
PATH and for every executable listed in ``AFD_TEST_FFMPEG_EXTRA`` (separated like PATH), which
is how other FFmpeg generations are checked.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from afd import capture
from afd.contracts import CaptureFailed, CaptureRequest, SampleSpec, tool
from afd.formats import LAYOUTS, layout_channels

from . import support

FFMPEG = shutil.which(tool("ffmpeg"))
FFPROBE = shutil.which(tool("ffprobe"))
RATE = 48000
RAW_FORMAT = {"u8": "u8", "s16le": "s16le", "s24le": "s24le", "s32le": "s32le", "float32le": "f32le"}
WIDTH = {"u8": 1, "s16le": 2, "s24le": 3, "s32le": 4, "float32le": 4}


def ffmpeg_builds():
    extra = [path for path in os.environ.get("AFD_TEST_FFMPEG_EXTRA", "").split(os.pathsep) if path]
    return [FFMPEG] + extra


def run(argv, **options):
    result = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    if result.returncode != 0:
        raise AssertionError("%s failed: %s" % (argv[0], result.stderr.decode("utf-8", "replace")))
    return result.stdout


def probed_channels(path):
    """Channel names FFmpeg sees in a file, in order."""
    stream = json.loads(run([
        FFPROBE, "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,sample_rate,channels,channel_layout", "-of", "json",
        str(path),
    ]).decode("utf-8"))["streams"][0]
    layout = stream["channel_layout"]
    listed = re.match(r"^\d+ channels \((.+)\)$", layout)
    return stream, layout_channels(listed.group(1) if listed else layout)


@unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg and ffprobe")
class RealRecorderCase(unittest.TestCase):
    def setUp(self):
        self.tools = support.Tools(self)
        feeder = self.tools.bin / "parec"
        shutil.copyfile(str(support.MOCK_DIR / "feeder_mock.py"), str(feeder))
        self.tools.activate()
        os.environ["AFD_FFMPEG"] = FFMPEG

    def signal_file(self, name, sample_format, channels, seconds, expression="0.2*sin(2*PI*%d*t)+0.05*random(%d)"):
        """`seconds` of a distinct tone plus noise per channel, as raw PCM in `sample_format`."""
        path = self.tools.root / name
        sources = "|".join(expression % (300 + 111 * index, index) for index in range(len(channels)))
        run([
            FFMPEG, "-v", "error", "-y", "-f", "lavfi",
            "-i", "aevalsrc=%s:sample_rate=%d:duration=%s" % (sources, RATE, seconds),
            "-c:a", "pcm_" + RAW_FORMAT[sample_format], "-f", RAW_FORMAT[sample_format], str(path),
        ])
        return path

    def record(self, source_file, sample_format, channels, pace=0, stop=None, **options):
        environment = {"FEED_FILE": str(source_file), "FEED_BYTES_PER_SECOND": str(pace)}
        with mock.patch.dict(os.environ, environment):
            return capture.record(
                CaptureRequest(
                    source="afd_sink.monitor",
                    spec=SampleSpec(sample_format, RATE, len(channels)),
                    channels=tuple(channels),
                    master_path=self.tools.master(),
                    backend="parec",
                    **options
                ),
                stop or threading.Event(),
            )


class PassThroughTests(RealRecorderCase):
    def test_every_sample_reaches_the_master_unchanged_while_it_is_metered(self):
        cases = (
            ("float32le", "stereo"),
            ("float32le", "5.1(side)"),
            ("float32le", "7.1"),
            ("float32le", "7.1.4"),
            ("s16le", "5.1"),
            ("s24le", "7.1"),
            ("s32le", "quad"),
            ("u8", "stereo"),
        )
        for build in ffmpeg_builds():
            for sample_format, layout in cases:
                with self.subTest(ffmpeg=build, format=sample_format, layout=layout):
                    os.environ["AFD_FFMPEG"] = build
                    channels = LAYOUTS[layout]
                    source = self.signal_file("signal.raw", sample_format, channels, 1.0)
                    result = self.record(source, sample_format, channels, duration_s=1.0)

                    self.assertEqual(result.stop_reason, "duration")
                    self.assertEqual(result.warnings, ())
                    self.assertEqual(result.duration_s, 1.0)
                    expected = source.read_bytes()
                    if sample_format == "u8":
                        expected = bytes((value - 128) & 0xFF for value in expected)
                    master = support.Caf(self.tools.master())
                    self.assertEqual(master.bytes_per_frame, len(channels) * WIDTH[sample_format])
                    self.assertEqual(len(master.samples), len(expected))
                    self.assertTrue(master.samples == expected, "the master differs from the captured PCM")

    def test_ffmpeg_reads_back_the_layout_the_master_declares(self):
        layouts = ("mono", "stereo", "2.1", "quad", "5.0", "5.1", "5.1(side)", "6.1", "7.1",
                   "7.1(wide)", "5.1.2", "7.1.4")
        for layout in layouts:
            with self.subTest(layout=layout):
                channels = LAYOUTS[layout]
                source = self.signal_file("signal.raw", "float32le", channels, 0.2)
                self.record(source, "float32le", channels, duration_s=0.2)
                stream, read_back = probed_channels(self.tools.master())
                self.assertEqual(read_back, channels)
                self.assertEqual(stream["codec_name"], "pcm_f32le")
                self.assertEqual(int(stream["sample_rate"]), RATE)
                decoded = run([FFMPEG, "-v", "error", "-i", str(self.tools.master()),
                               "-c:a", "pcm_f32le", "-f", "f32le", "-"])
                self.assertTrue(decoded == source.read_bytes(), "decoding the master changed it")

    def test_a_source_order_is_stored_natively_whatever_was_requested(self):
        source = self.signal_file("signal.raw", "float32le", LAYOUTS["5.1"], 0.2)
        result = self.record(source, "float32le", ("FL", "FR", "BL", "BR", "FC", "LFE"), duration_s=0.2)
        self.assertEqual(result.channels, LAYOUTS["5.1"])
        self.assertEqual(probed_channels(self.tools.master())[1], LAYOUTS["5.1"])


class MeterTests(RealRecorderCase):
    def program(self, lead_s, tone_s, tail_s, amplitude=0.25):
        """Silence, a stereo tone, silence: the shape of a program between pauses."""
        path = self.tools.root / "program.raw"
        # Commas inside an expression are escaped: bare ones separate filters.
        expression = "if(between(t\\,%s\\,%s)\\,%s*sin(2*PI*440*t)\\,0)" % (
            lead_s, lead_s + tone_s, amplitude)
        run([
            FFMPEG, "-v", "error", "-y", "-f", "lavfi",
            "-i", "aevalsrc=%s|%s:sample_rate=%d:duration=%s"
            % (expression, expression, RATE, lead_s + tone_s + tail_s),
            "-c:a", "pcm_f32le", "-f", "f32le", str(path),
        ])
        return path

    def test_silence_after_the_program_stops_the_capture(self):
        for build in ffmpeg_builds():
            with self.subTest(ffmpeg=build):
                os.environ["AFD_FFMPEG"] = build
                source = self.program(0.5, 1.0, 4.0)
                started = time.monotonic()
                result = self.record(source, "float32le", ("FL", "FR"), pace=4 * RATE * 8,
                                     stop_after_silence_s=1.0)
                self.assertEqual(result.stop_reason, "silence")
                self.assertLess(time.monotonic() - started, 3.0)
                # The program ends at 1.5 s and is fed at four times real time; the meter
                # resolves a tenth of a second.
                self.assertGreaterEqual(result.duration_s, 2.5)
                self.assertLess(result.duration_s, 3.6)
                master = support.Caf(self.tools.master())
                self.assertTrue(master.samples == source.read_bytes()[:len(master.samples)])

    def test_leading_silence_does_not_count(self):
        source = self.program(2.0, 0.5, 0.2)
        result = self.record(source, "float32le", ("FL", "FR"), stop_after_silence_s=1.0, duration_s=2.7)
        self.assertEqual(result.stop_reason, "duration")

    def test_a_program_below_the_threshold_is_silence(self):
        source = self.program(0.2, 1.0, 1.5, amplitude=0.00005)      # -86 dBFS
        loud_enough = self.record(source, "float32le", ("FL", "FR"), stop_after_silence_s=1.0,
                                  silence_threshold_db=-90.0, duration_s=2.7)
        self.assertEqual(loud_enough.stop_reason, "silence")
        too_quiet = self.record(source, "float32le", ("FL", "FR"), stop_after_silence_s=1.0,
                                silence_threshold_db=-80.0, duration_s=2.7)
        self.assertEqual(too_quiet.stop_reason, "duration")

    def test_one_loud_channel_among_many_is_audio(self):
        path = self.tools.root / "lfe-only.raw"
        quiet = ["0"] * 6
        quiet[3] = "if(lt(t\\,1)\\,0.1*sin(2*PI*60*t)\\,0)"
        run([
            FFMPEG, "-v", "error", "-y", "-f", "lavfi",
            "-i", "aevalsrc=%s:sample_rate=%d:duration=2.5" % ("|".join(quiet), RATE),
            "-c:a", "pcm_f32le", "-f", "f32le", str(path),
        ])
        result = self.record(path, "float32le", LAYOUTS["5.1"], stop_after_silence_s=1.0, duration_s=2.5)
        self.assertEqual(result.stop_reason, "silence")

    def test_a_signal_above_full_scale_is_reported(self):
        source = self.signal_file("hot.raw", "float32le", ("FL", "FR"), 0.5, expression="1.5*sin(2*PI*%d*t)+0*%d")
        result = self.record(source, "float32le", ("FL", "FR"), duration_s=0.5)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("exceeds full scale by 3.5", result.warnings[0])
        self.assertTrue(support.Caf(self.tools.master()).samples == source.read_bytes())


class InterruptedWriterTests(RealRecorderCase):
    def paced(self, seconds=20.0):
        channels = LAYOUTS["7.1"]
        source = self.signal_file("long.raw", "float32le", channels, seconds)
        return source, channels, RATE * len(channels) * 4

    def wait_for_audio(self, channels, seconds):
        """Return once the master holds that much audio, however slowly the pipeline started."""
        master = self.tools.master()
        wanted = int(seconds * RATE) * len(channels) * 4 + 4096      # and the header
        deadline = time.monotonic() + 30.0
        while not master.exists() or master.stat().st_size < wanted:
            if time.monotonic() >= deadline:
                self.fail("the master did not reach %.2f s of audio" % seconds)
            time.sleep(0.01)

    def children(self):
        """pids of the ffmpeg processes started by this test process."""
        found = []
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                stat = Path("/proc", entry, "stat").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            fields = stat[stat.rfind(")") + 2:].split()
            if int(fields[1]) == os.getpid() and "(ffmpeg)" in stat:
                found.append(int(entry))
        return found

    def assert_readable_prefix(self, path, source, channels):
        stream, read_back = probed_channels(path)
        self.assertEqual(read_back, channels)
        self.assertEqual(stream["codec_name"], "pcm_f32le")
        decoded = subprocess.run(
            [FFMPEG, "-v", "error", "-i", str(path), "-c:a", "pcm_f32le", "-f", "f32le", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(decoded.returncode, 0)
        frame_bytes = 4 * len(channels)
        frames = len(decoded.stdout) // frame_bytes
        self.assertGreater(frames, RATE // 4)
        whole = decoded.stdout[:frames * frame_bytes]
        self.assertTrue(whole == source.read_bytes()[:len(whole)], "the readable part differs from the capture")
        return frames

    def test_master_is_readable_while_it_is_being_written(self):
        source, channels, pace = self.paced()
        stop = threading.Event()
        outcome = []
        thread = threading.Thread(
            target=lambda: outcome.append(self.record(source, "float32le", channels, pace=pace, stop=stop))
        )
        thread.start()
        try:
            self.wait_for_audio(channels, 0.5)
            # What a reader finds if afd and its recorder vanish at this very moment.
            snapshot = self.tools.root / "snapshot.caf"
            shutil.copyfile(str(self.tools.master()), str(snapshot))
        finally:
            stop.set()
            thread.join(10.0)
        self.assertEqual(support.Caf(snapshot).data_size, -1)
        self.assert_readable_prefix(snapshot, source, channels)
        self.assertEqual(outcome[0].stop_reason, "stop-event")
        self.assertEqual(self.children(), [])

    def test_master_survives_a_killed_recorder(self):
        source, channels, pace = self.paced()
        failure = []

        def body():
            try:
                self.record(source, "float32le", channels, pace=pace)
            except CaptureFailed as exc:
                failure.append(exc)

        thread = threading.Thread(target=body)
        thread.start()
        self.wait_for_audio(channels, 0.5)
        recorders = self.children()
        self.assertEqual(len(recorders), 1)
        os.kill(recorders[0], signal.SIGKILL)
        thread.join(10.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(failure), 1)
        frames = self.assert_readable_prefix(self.tools.master(), source, channels)
        # The interrupted file was closed: its size is declared and a whole number of frames.
        master = support.Caf(self.tools.master())
        self.assertEqual(master.data_size, 4 + frames * master.bytes_per_frame)
        self.assertEqual(len(master.samples), frames * master.bytes_per_frame)
        self.assertEqual(self.children(), [])

    def test_stop_event_keeps_everything_the_producer_delivered(self):
        source, channels, pace = self.paced()
        stop = threading.Event()

        def stop_when_recording():
            try:
                self.wait_for_audio(channels, 0.6)
            finally:
                stop.set()

        watcher = threading.Thread(target=stop_when_recording)
        watcher.start()
        result = self.record(source, "float32le", channels, pace=pace, stop=stop)
        watcher.join()
        self.assertEqual(result.stop_reason, "stop-event")
        self.assertEqual(result.warnings, ())
        master = support.Caf(self.tools.master())
        self.assertGreater(master.frames, RATE // 2)
        self.assertLess(master.frames, 20 * RATE)       # it ended by the stop, not with its input
        self.assertEqual(result.duration_s, master.frames / float(RATE))
        self.assertTrue(master.samples == source.read_bytes()[:len(master.samples)])


if __name__ == "__main__":
    unittest.main()
