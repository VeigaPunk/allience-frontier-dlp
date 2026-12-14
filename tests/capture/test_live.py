"""Live tests for ``afd.capture`` against the real audio server.

Every test in this module runs only with ``AFD_LIVE=1``.  Without it, importing
the module has no side effect: no ``pactl`` call and no directory creation.
"""
from __future__ import annotations

import array
import math
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

from afd import capture
from afd.contracts import CaptureFailed, SampleSpec
from afd.formats import LAYOUTS

from . import live_support as live

SKIP = unittest.skipUnless(live.LIVE, "set AFD_LIVE=1 to run the live capture tests")

# ffmpeg's pulse input asks for an unnamed WAVEEX channel map, which cannot
# express these two layouts without server remixing.
FFMPEG_PULSE_REFUSED = ("5.1(side)", "quad")

NEEDLE_FRAMES = 64
NEEDLE_FRAME = 48000
COMPARE_FRAME = 4800

HELPER = r"""
import sys
import threading
from pathlib import Path

from afd import capture
from afd.contracts import CaptureRequest, SampleSpec
from afd.formats import layout_channels

source, layout, master, backend = sys.argv[1:5]
channels = layout_channels(layout)
request = CaptureRequest(
    source=source,
    spec=SampleSpec("float32le", 48000, len(channels)),
    channels=channels,
    master_path=Path(master),
    backend=backend,
)
capture.record(request, threading.Event())
"""


# -- shared assertions -----------------------------------------------------------------------


def assert_stream(case: unittest.TestCase, master: Path, sink: live.NullSink, layout: str) -> None:
    stream = live.probe_stream(master)
    case.assertEqual(stream["codec_name"], "pcm_f32le", "master is not float32 PCM")
    case.assertEqual(stream["sample_fmt"], "flt", "master is not float samples")
    case.assertEqual(int(stream["sample_rate"]), sink.rate, "master rate changed")
    case.assertEqual(int(stream["channels"]), len(sink.channels), "master channel count changed")
    case.assertEqual(stream["channel_layout"], layout, "master declares another layout")


def decoded_frames(case: unittest.TestCase, master: Path, channels: int) -> Tuple[int, bytes]:
    data = live.decode_f32(master)
    frame_bytes = 4 * channels
    case.assertEqual(len(data) % frame_bytes, 0, "decoded samples do not form whole frames")
    return len(data) // frame_bytes, data


def samples_from(data: bytes) -> array.array:
    samples = array.array("f")
    samples.frombytes(data)
    return samples


def assert_tones(case: unittest.TestCase, levels: List[List[float]], channels: int) -> float:
    """Strict diagonal level and crosstalk rule; returns the worst crosstalk in dB."""
    worst = -math.inf
    for channel in range(channels):
        main = levels[channel][channel]
        case.assertGreater(main, 0.0, "channel %d carries no tone" % channel)
        deviation = 20.0 * math.log10(main / 0.25)
        case.assertLessEqual(
            abs(deviation), 0.5,
            "channel %d is %.2f dB from the played amplitude" % (channel, deviation),
        )
        for tone in range(channels):
            if tone == channel:
                continue
            if levels[channel][tone] <= 0.0:
                continue
            crosstalk = 20.0 * math.log10(levels[channel][tone] / main)
            worst = max(worst, crosstalk)
            case.assertLess(
                crosstalk, -60.0,
                "channel %d hears tone %d at %.1f dB" % (channel, tone, crosstalk),
            )
    return worst


def report(line: str) -> None:
    """Put a measured value into the run log."""
    print(line, file=sys.stderr, flush=True)


def report_crosstalk(layout: str, backend: str, worst: float) -> None:
    print(
        "crosstalk layout=%-8s backend=%-12s worst=%7.1f dB" % (layout, backend, worst),
        file=sys.stderr,
        flush=True,
    )


def find_aligned(haystack: bytes, needle: bytes, alignment: int) -> Optional[int]:
    position = haystack.find(needle)
    while position != -1:
        if position % alignment == 0:
            return position
        position = haystack.find(needle, position + 1)
    return None


def first_differing_frame(actual: bytes, expected: bytes, frame_bytes: int) -> Optional[int]:
    limit = min(len(actual), len(expected))
    for offset in range(0, limit - frame_bytes + 1, frame_bytes):
        if actual[offset:offset + frame_bytes] != expected[offset:offset + frame_bytes]:
            return offset // frame_bytes
    return None


def assert_bit_exact(
    case: unittest.TestCase,
    master: Path,
    reference: bytes,
    frame_bytes: int,
) -> None:
    captured = live.decode_f32(master)
    case.assertEqual(len(captured) % frame_bytes, 0, "captured samples are not whole frames")
    needle_start = NEEDLE_FRAME * frame_bytes
    needle = captured[needle_start:needle_start + NEEDLE_FRAMES * frame_bytes]
    case.assertEqual(
        len(needle), NEEDLE_FRAMES * frame_bytes, "capture is shorter than the needle window"
    )
    position = find_aligned(reference, needle, frame_bytes)
    case.assertIsNotNone(
        position,
        "the %d-frame needle from capture frame %d is not in the reference frame-aligned"
        % (NEEDLE_FRAMES, NEEDLE_FRAME),
    )
    assert position is not None
    reference_frame = position // frame_bytes
    captured_frames = len(captured) // frame_bytes
    reference_frames = len(reference) // frame_bytes
    reference_start = reference_frame + COMPARE_FRAME - NEEDLE_FRAME
    case.assertGreaterEqual(reference_start, 0, "the capture starts before the reference")
    case.assertLessEqual(
        reference_start + captured_frames - COMPARE_FRAME,
        reference_frames,
        "the reference is shorter than the captured program",
    )
    actual = captured[COMPARE_FRAME * frame_bytes:]
    expected = reference[
        reference_start * frame_bytes:
        (reference_start + captured_frames - COMPARE_FRAME) * frame_bytes
    ]
    case.assertEqual(len(actual), len(expected), "capture and reference lengths differ")
    first = first_differing_frame(actual, expected, frame_bytes)
    case.assertEqual(
        actual == expected,
        True,
        "capture differs from the reference at capture frame %s"
        % ("outside the common range" if first is None else str(COMPARE_FRAME + first)),
    )


def last_audible_frame(samples: array.array, channels: int, threshold: float = 1e-4) -> Optional[int]:
    frames = len(samples) // channels
    for frame in range(frames - 1, -1, -1):
        base = frame * channels
        for channel in range(channels):
            if abs(samples[base + channel]) >= threshold:
                return frame
    return None


# -- 1. channel matrix -----------------------------------------------------------------------


@SKIP
class ChannelMatrixTests(live.LiveCase):
    """One distinct tone per channel comes back on its own channel only."""

    def _run_layout(self, layout: str) -> None:
        sink = live.NullSink(self, layout)
        tone = live.tone_file(
            self.scratch / ("tone-40s-%s.f32" % live.tag_for(layout)), layout, 40.0
        )
        player = live.Player(sink, tone)
        player.wait_playing()
        with self.environment(sink):
            for backend in self.backends:
                with self.subTest(backend=backend):
                    self._capture(sink, layout, backend)

    def _capture(self, sink: live.NullSink, layout: str, backend: str) -> None:
        master = self.master("matrix-%s-%s" % (live.tag_for(layout), live.tag_for(backend)))
        capture_request = live.request(
            sink.monitor, sink.channels, sink.spec, master, backend=backend, duration_s=1.5
        )
        if backend == "ffmpeg-pulse" and layout in FFMPEG_PULSE_REFUSED:
            with self.assertRaises(CaptureFailed) as caught:
                capture.record(capture_request, threading.Event())
            self.assertIn(layout, str(caught.exception), "refusal does not name the layout")
            return

        result = capture.record(capture_request, threading.Event())
        self.assertEqual(result.stop_reason, "duration")
        self.assertEqual(result.channels, sink.channels)
        self.assertEqual(result.spec, sink.spec)
        if backend == "auto":
            self.assertIn(result.backend, self.probed)
        else:
            self.assertEqual(result.backend, backend)
        self.assertEqual(result.warnings, ())
        assert_stream(self, master, sink, layout)

        channels = len(sink.channels)
        frames, data = decoded_frames(self, master, channels)
        self.assertEqual(frames, 1.5 * sink.rate)
        samples = samples_from(data)
        levels = live.tone_levels(samples, channels, sink.rate, 12000, sink.rate)
        worst = assert_tones(self, levels, channels)
        report_crosstalk(layout, backend, worst)

    def test_stereo(self) -> None:
        self._run_layout("stereo")

    def test_5_1(self) -> None:
        self._run_layout("5.1")

    def test_5_1_side(self) -> None:
        self._run_layout("5.1(side)")

    def test_7_1(self) -> None:
        self._run_layout("7.1")

    def test_quad(self) -> None:
        self._run_layout("quad")

    def test_a_source_in_another_channel_order_is_stored_by_name(self) -> None:
        # The order ALSA surround devices use. The master holds the same channels in
        # FFmpeg's order, each still carrying what the source played on that position.
        order = "FL+FR+BL+BR+FC+LFE"
        sink = live.NullSink(self, order)
        tone = live.tone_file(self.scratch / "tone-40s-alsa-order.f32", order, 40.0)
        player = live.Player(sink, tone)
        player.wait_playing()
        native = LAYOUTS["5.1"]
        with self.environment(sink):
            for backend in self.backends:
                with self.subTest(backend=backend):
                    master = self.master("order-%s" % live.tag_for(backend))
                    result = capture.record(
                        live.request(sink.monitor, sink.channels, sink.spec, master,
                                     backend=backend, duration_s=1.5),
                        threading.Event(),
                    )
                    self.assertEqual(result.channels, native)
                    self.assertEqual(live.probe_stream(master)["channel_layout"], "5.1")
                    _, data = decoded_frames(self, master, 6)
                    levels = live.tone_levels(samples_from(data), 6, sink.rate, 12000, sink.rate)
                    # Row c of `levels` is master channel c; reorder its columns so that
                    # column c is the tone the source played on that same position.
                    by_name = [
                        [row[sink.channels.index(name)] for name in native] for row in levels
                    ]
                    report_crosstalk(order, backend, assert_tones(self, by_name, 6))


@SKIP
class SampleFormatTests(live.LiveCase):
    def test_integer_formats_arrive_at_their_true_level(self) -> None:
        sink = live.NullSink(self, "stereo")
        tone = live.tone_file(self.scratch / "tone-60s-formats.f32", "stereo", 60.0)
        player = live.Player(sink, tone)
        player.wait_playing()
        # request format -> (format of the master, its PCM codec)
        formats = {
            "s16le": ("s16le", "pcm_s16le"),
            "s24le": ("s24le", "pcm_s24le"),
            "s24-32le": ("s32le", "pcm_s32le"),
            "s32le": ("s32le", "pcm_s32le"),
        }
        with self.environment(sink):
            for name, (stored, codec) in formats.items():
                for backend in self.probed:
                    with self.subTest(format=name, backend=backend):
                        master = self.master("format-%s-%s" % (live.tag_for(name), live.tag_for(backend)))
                        capture_request = live.request(
                            sink.monitor, sink.channels, SampleSpec(name, sink.rate, 2), master,
                            backend=backend, duration_s=1.5,
                        )
                        if (backend, name) == ("pw-record", "s24le"):
                            with self.assertRaises(CaptureFailed):
                                capture.record(capture_request, threading.Event())
                            continue
                        result = capture.record(capture_request, threading.Event())
                        self.assertEqual(result.spec, SampleSpec(stored, sink.rate, 2))
                        stream = live.probe_stream(master)
                        self.assertEqual(stream["codec_name"], codec)
                        self.assertEqual(stream["channel_layout"], "stereo")
                        frames, data = decoded_frames(self, master, 2)
                        self.assertEqual(frames, 1.5 * sink.rate)
                        levels = live.tone_levels(samples_from(data), 2, sink.rate, 12000, sink.rate)
                        assert_tones(self, levels, 2)


# -- 2. bit exactness ------------------------------------------------------------------------


@SKIP
class BitExactTests(live.LiveCase):
    def test_float32_noise_is_identical(self) -> None:
        sink = live.NullSink(self, "stereo")
        reference = live.noise_file(self.scratch / "noise-8s.f32", 2, 8.0)
        reference_bytes = reference.read_bytes()
        frame_bytes = 4 * 2
        with self.environment(sink):
            for backend in self.backends:
                with self.subTest(backend=backend):
                    # Each backend must record while the reference is playing: one
                    # 8 s file cannot cover four serial 3 s captures.
                    player = live.Player(sink, reference)
                    player.wait_playing()
                    try:
                        master = self.master("bitexact-%s" % live.tag_for(backend))
                        capture_request = live.request(
                            sink.monitor, sink.channels, sink.spec, master,
                            backend=backend, duration_s=3.0,
                        )
                        result = capture.record(capture_request, threading.Event())
                        self.assertEqual(result.stop_reason, "duration")
                        assert_bit_exact(self, master, reference_bytes, frame_bytes)
                    finally:
                        player.stop()


# -- 3. long capture -------------------------------------------------------------------------


@SKIP
class LongCaptureTests(live.LiveCase):
    def test_sixty_seconds_lose_no_sample(self) -> None:
        sink = live.NullSink(self, "stereo")
        reference = live.noise_file(self.scratch / "noise-70s.f32", 2, 70.0)
        reference_bytes = reference.read_bytes()
        frame_bytes = 4 * 2
        player = live.Player(sink, reference)
        player.wait_playing()
        calls: List[Tuple[str, live.Call]] = []
        with self.environment(sink):
            for backend in self.backends:
                master = self.master("long-%s" % live.tag_for(backend))
                capture_request = live.request(
                    sink.monitor, sink.channels, sink.spec, master,
                    backend=backend, duration_s=60.0,
                )
                calls.append((backend, live.Call(capture_request).start()))
            try:
                deadline = time.monotonic() + 75.0
                outcomes: List[Tuple[str, live.Call, bool]] = []
                for backend, call in calls:
                    remaining = max(0.0, deadline - time.monotonic())
                    outcomes.append((backend, call, call.finish(remaining)))
                for backend, call, finished in outcomes:
                    with self.subTest(backend=backend):
                        self.assertTrue(finished, "record(%s) did not return within 75 s" % backend)
                        if not finished:
                            continue
                        self.assertIsNone(call.error, "record(%s) raised %r" % (backend, call.error))
                        result = call.result
                        self.assertEqual(result.stop_reason, "duration")
                        frames, _ = decoded_frames(self, result.master_path, 2)
                        report("sixty seconds backend=%-12s frames=%d (expected %d) wall=%.2f s"
                               % (backend, frames, 60 * sink.rate, call.elapsed))
                        self.assertLessEqual(abs(frames - 60 * sink.rate), 4800)
                        self.assertLessEqual(abs(result.duration_s - 60.0), 0.1)
                        self.assertEqual(result.warnings, ())
                        self.assertIsNotNone(call.elapsed)
                        self.assertGreaterEqual(call.elapsed, 59.5)
                        self.assertLessEqual(call.elapsed, 63.0)
                        assert_bit_exact(self, result.master_path, reference_bytes, frame_bytes)
            finally:
                for _, call in calls:
                    call.stop.set()
                for _, call in calls:
                    call.finish(10.0)


# -- 4. killing the recorder -----------------------------------------------------------------


@SKIP
class KillTests(live.LiveCase):
    def _seven_one_sink(self) -> live.NullSink:
        sink = live.NullSink(self, "7.1")
        tone = live.tone_file(self.scratch / "tone-7_1-20s.f32", "7.1", 20.0)
        player = live.Player(sink, tone)
        player.wait_playing()
        return sink

    def _assert_killed_master(self, sink: live.NullSink, layout: str, master: Path) -> None:
        assert_stream(self, master, sink, layout)
        frames, data = decoded_frames(self, master, len(sink.channels))
        self.assertGreaterEqual(frames, int(1.5 * sink.rate))
        samples = samples_from(data)
        levels = live.tone_levels(samples, len(sink.channels), sink.rate, 12000, sink.rate)
        assert_tones(self, levels, len(sink.channels))

    def test_master_is_readable_after_the_recorder_is_killed(self) -> None:
        sink = self._seven_one_sink()
        with self.environment(sink):
            for backend in ("auto", "parec"):
                with self.subTest(backend=backend):
                    self._kill_recorder(sink, backend)

    def _kill_recorder(self, sink: live.NullSink, backend: str) -> None:
        master = self.master("kill-%s" % live.tag_for(backend))
        capture_request = live.request(
            sink.monitor, sink.channels, sink.spec, master, backend=backend
        )
        before = {pid for pid, _ in live.children_of(os.getpid())}
        call = live.Call(capture_request).start()
        new: List[Tuple[int, str]] = []
        try:
            time.sleep(2.5)
            new = [(pid, comm) for pid, comm in live.children_of(os.getpid()) if pid not in before]
            ffmpeg_pids = [pid for pid, comm in new if comm == "ffmpeg"]
            self.assertEqual(
                len(ffmpeg_pids), 1, "expected one ffmpeg recorder among %r" % (new,)
            )
            os.kill(ffmpeg_pids[0], signal.SIGKILL)
            self.assertTrue(call.finish(5.0), "record did not return within 5 s of the kill")
            self.assertFalse(
                [pid for pid, _ in live.children_of(os.getpid()) if pid in {item[0] for item in new}],
                "recorder children survived the kill",
            )
            self.assertTrue(
                call.error is None or isinstance(call.error, CaptureFailed),
                "record raised %r instead of returning or raising CaptureFailed" % (call.error,),
            )
            self._assert_killed_master(sink, "7.1", master)
        finally:
            call.stop.set()
            call.finish(5.0)
            live.kill_pids([pid for pid, _ in new])
            live.kill_pids([pid for pid, _ in live.children_of(os.getpid()) if pid not in before])

    def test_children_die_with_the_calling_process(self) -> None:
        sink = self._seven_one_sink()
        with self.environment(sink):
            for backend in ("auto", "parec"):
                with self.subTest(backend=backend):
                    self._kill_helper(sink, backend)

    def _kill_helper(self, sink: live.NullSink, backend: str) -> None:
        master = self.master("orphan-%s" % live.tag_for(backend))
        helper = subprocess.Popen(
            [
                sys.executable, "-c", HELPER,
                sink.monitor, sink.layout, str(master), backend,
            ],
            cwd=str(live.REPO_ROOT),
            env=dict(os.environ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        children: List[int] = []
        try:
            time.sleep(2.5)
            children = [pid for pid, _ in live.children_of(helper.pid)]
            self.assertTrue(children, "the helper started no capture process")
            helper.kill()
            helper.wait(timeout=5.0)
            self.assertTrue(
                live.wait_until(
                    lambda: not [pid for pid in children if live.process_alive(pid)], 5.0
                ),
                "capture children survived the killed caller: %r"
                % ([pid for pid in children if live.process_alive(pid)],),
            )
            self._assert_killed_master(sink, "7.1", master)
        finally:
            live.kill_process(helper)
            live.kill_pids(children)


# -- 5. stop policies ------------------------------------------------------------------------


@SKIP
class StopTests(live.LiveCase):
    def test_silence_stops_after_the_program_ends(self) -> None:
        sink = live.NullSink(self, "stereo")
        tone = live.tone_file(self.scratch / "tone-2s.f32", "stereo", 2.0)
        with self.environment(sink):
            for backend in self.backends:
                with self.subTest(backend=backend):
                    master = self.master("silence-%s" % live.tag_for(backend))
                    capture_request = live.request(
                        sink.monitor, sink.channels, sink.spec, master,
                        backend=backend, stop_after_silence_s=1.5,
                    )
                    call = live.Call(capture_request).start()
                    player: Optional[live.Player] = None
                    try:
                        time.sleep(0.5)
                        player = live.Player(sink, tone)
                        result = call.wait(15.0)
                    finally:
                        if player is not None:
                            player.stop()
                        call.stop.set()
                        call.finish(5.0)
                    self.assertEqual(result.stop_reason, "silence")
                    channels = len(sink.channels)
                    frames, data = decoded_frames(self, master, channels)
                    last = last_audible_frame(samples_from(data), channels)
                    self.assertIsNotNone(last, "capture holds no audible program")
                    trailing = (frames - 1 - last) / float(sink.rate)
                    report("silence stop backend=%-12s asked=1.50 s recorded after the program=%.2f s"
                           % (backend, trailing))
                    self.assertGreaterEqual(trailing, 1.4)
                    self.assertLessEqual(trailing, 2.5)
                    self.assertGreaterEqual(result.duration_s, 3.3)
                    self.assertLessEqual(result.duration_s, 6.0)

    def test_silence_alone_never_stops(self) -> None:
        sink = live.NullSink(self, "stereo")
        with self.environment(sink):
            for backend in self.backends:
                with self.subTest(backend=backend):
                    master = self.master("silent-alone-%s" % live.tag_for(backend))
                    capture_request = live.request(
                        sink.monitor, sink.channels, sink.spec, master,
                        backend=backend, stop_after_silence_s=0.5, duration_s=2.0,
                    )
                    result = capture.record(capture_request, threading.Event())
                    self.assertEqual(result.stop_reason, "duration")

    def test_stop_event_returns_quickly(self) -> None:
        sink = live.NullSink(self, "stereo")
        tone = live.tone_file(self.scratch / "tone-40s-stop.f32", "stereo", 40.0)
        player = live.Player(sink, tone)
        player.wait_playing()
        with self.environment(sink):
            for backend in self.backends:
                with self.subTest(backend=backend):
                    master = self.master("stop-event-%s" % live.tag_for(backend))
                    capture_request = live.request(
                        sink.monitor, sink.channels, sink.spec, master, backend=backend
                    )
                    stop = threading.Event()
                    call = live.Call(capture_request, stop=stop).start()
                    try:
                        time.sleep(2.0)
                        signalled_at = time.monotonic()
                        stop.set()
                        self.assertTrue(call.finish(5.0), "record did not return after the stop event")
                        delay = call.finished - signalled_at
                        report("stop event backend=%-12s returned after %.2f s" % (backend, delay))
                        self.assertLess(delay, 1.5, "stop event took %.2f s" % delay)
                        self.assertIsNone(call.error, "record raised %r" % (call.error,))
                        result = call.result
                        self.assertEqual(result.stop_reason, "stop-event")
                        frames, _ = decoded_frames(self, master, len(sink.channels))
                        decoded_s = frames / float(sink.rate)
                        self.assertGreaterEqual(decoded_s, 1.2)
                        self.assertLessEqual(decoded_s, 3.0)
                        self.assertLess(abs(result.duration_s - decoded_s), 0.15)
                    finally:
                        stop.set()
                        call.finish(5.0)

    def test_source_gone_ends_the_capture(self) -> None:
        for backend in self.backends:
            with self.subTest(backend=backend):
                sink = live.NullSink(self, "stereo")
                with self.environment(sink):
                    master = self.master("source-gone-%s" % live.tag_for(backend))
                    capture_request = live.request(
                        sink.monitor, sink.channels, sink.spec, master, backend=backend
                    )
                    call = live.Call(capture_request).start()
                    try:
                        time.sleep(2.0)
                        unloaded_at = time.monotonic()
                        sink.unload()
                        self.assertTrue(call.finish(3.0), "record did not notice the removed source")
                        report("source gone backend=%-12s noticed after %.2f s"
                               % (backend, call.finished - unloaded_at))
                        self.assertLess(call.finished - unloaded_at, 3.0)
                        self.assertIsNone(call.error, "record raised %r" % (call.error,))
                        result = call.result
                        self.assertEqual(result.stop_reason, "source-gone")
                        frames, _ = decoded_frames(self, master, len(sink.channels))
                        self.assertGreaterEqual(frames, int(1.0 * sink.rate))
                    finally:
                        call.stop.set()
                        call.finish(5.0)
                        sink.unload()

    def test_missing_source_fails_fast(self) -> None:
        sink = live.NullSink(self, "stereo")
        missing = "%smissing_%d.monitor" % (live.SINK_PREFIX, os.getpid())
        with self.environment(sink):
            for backend in self.backends:
                with self.subTest(backend=backend):
                    master = self.master("missing-%s" % live.tag_for(backend))
                    capture_request = live.request(
                        missing, sink.channels, sink.spec, master, backend=backend
                    )
                    before = dict(live.children_of(os.getpid()))
                    started = time.monotonic()
                    with self.assertRaises(CaptureFailed):
                        capture.record(capture_request, threading.Event())
                    self.assertLess(time.monotonic() - started, 3.0)
                    self.assertEqual(dict(live.children_of(os.getpid())), before)


# -- 6. progress -----------------------------------------------------------------------------


@SKIP
class ProgressTests(live.LiveCase):
    def test_progress_and_start_time(self) -> None:
        sink = live.NullSink(self, "stereo")
        tone = live.tone_file(self.scratch / "tone-40s-progress.f32", "stereo", 40.0)
        player = live.Player(sink, tone)
        player.wait_playing()
        seen: List[object] = []
        with self.environment(sink):
            capture_request = live.request(
                sink.monitor, sink.channels, sink.spec, self.master("progress"),
                backend="auto", duration_s=3.5,
            )
            started_at = time.time()
            result = capture.record(capture_request, threading.Event(), seen.append)
        # One call when the first audio arrives, then one a second.
        self.assertIn(len(seen), (4, 5))
        elapsed = [progress.elapsed_s for progress in seen]
        self.assertLess(elapsed[0], 0.6)
        for previous, current in zip(elapsed, elapsed[1:]):
            self.assertLess(previous, current, "progress elapsed_s does not increase")
        self.assertGreaterEqual(elapsed[-1], 2.5)
        self.assertLessEqual(elapsed[-1], 3.6)
        for progress in seen:
            self.assertTrue(progress.heard_audio, "progress heard no audio")
            self.assertEqual(progress.silent_for_s, 0.0)
        self.assertGreaterEqual(result.started_at, started_at - 0.2)
        self.assertLessEqual(result.started_at, started_at + 1.5)
