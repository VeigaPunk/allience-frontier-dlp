from __future__ import annotations

import signal
import threading
import time
import unittest
from unittest import mock

from afd import capture
from afd.capture import _recorder
from afd.contracts import CaptureFailed, CaptureRequest, MissingDependency, SampleSpec

from . import support
from .support import long_option, option

SURROUND_5_1 = ("FL", "FR", "FC", "LFE", "BL", "BR")
SURROUND_5_1_SIDE = ("FL", "FR", "FC", "LFE", "SL", "SR")
SURROUND_7_1 = ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR")
SIGINT = int(signal.SIGINT)
READY_S = 30.0        # far longer than the mocks ever need; only a hang reaches it


class RecordCase(unittest.TestCase):
    def setUp(self):
        self.tools = support.Tools(self)
        self.tools.activate()

    def request(self, **overrides):
        return support.request_for(self.tools, **overrides)

    def record(self, request=None, stop=False, on_progress=None):
        """Run one capture; with `stop`, end it once both mocks report that they are at work.

        Waiting for that report instead of a time keeps the tests independent of how long the
        toolchain queries and the start of the mocks take on this machine.
        """
        event = threading.Event()
        ended = threading.Event()
        tools = self.tools
        never_ready = []

        def stop_when_recording():
            deadline = time.monotonic() + READY_S
            while not ended.wait(0.01):
                if time.monotonic() >= deadline:
                    never_ready.append(True)
                elif not tools.recording():
                    continue
                event.set()
                return

        watcher = threading.Thread(target=stop_when_recording, daemon=True)
        if stop:
            watcher.start()
        try:
            return capture.record(request or self.request(), event, on_progress)
        finally:
            ended.set()
            if stop:
                watcher.join()
                self.assertFalse(never_ready, "the mocks did not start within %d s" % READY_S)

    def master(self):
        return support.Caf(self.tools.master())

    def patch_recorder(self, name, value):
        patcher = mock.patch.object(_recorder, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)


class StopTests(RecordCase):
    def test_stop_event_finishes_the_pulse_recorder_and_the_master(self):
        request = self.request()
        started = time.monotonic()
        result = self.record(request, stop=True)
        elapsed = time.monotonic() - started

        self.assertEqual(result.stop_reason, "stop-event")
        self.assertEqual(result.backend, "ffmpeg-pulse")
        self.assertEqual(result.spec, request.spec)
        self.assertEqual(result.channels, ("FL", "FR"))
        self.assertEqual(result.master_path, self.tools.master())
        self.assertEqual(result.duration_s, 1.0)
        self.assertEqual(result.warnings, ())
        self.assertEqual(result.command, tuple(self.tools.record_argv()))
        self.assertLess(elapsed, 2.0)
        self.assertLess(abs(result.started_at - time.time()), 5.0)

        master = self.master()
        self.assertEqual(master.channels(), ("FL", "FR"))
        self.assertEqual((master.rate, master.bits, master.flags), (48000.0, 16, 2))
        self.assertEqual(master.frames, 48000)
        self.assertEqual(master.data_size, 4 + 48000 * 4)
        self.assertEqual(self.tools.signals(), [SIGINT])
        self.tools.assert_dead("ffmpeg")

    def test_stop_event_ends_the_producer_and_lets_the_recorder_drain(self):
        for backend in ("parec", "pw-record"):
            with self.subTest(backend=backend):
                self.setUp()
                result = self.record(
                    self.request(channels=SURROUND_7_1, backend=backend), stop=True
                )
                self.assertEqual(result.stop_reason, "stop-event")
                self.assertEqual(result.backend, backend)
                self.assertEqual(self.tools.json(backend + ".state.json"), "term")
                # The recorder is never signalled: it reads its input to the end, so nothing
                # the producer delivered is dropped.
                self.assertEqual(self.tools.signals(), [])
                self.assertEqual(self.tools.json("ffmpeg.input.json"), "eof")
                self.assertEqual(self.master().frames, 48000)
                self.assertEqual(self.master().channels(), SURROUND_7_1)
                self.tools.assert_dead(backend)
                self.tools.assert_dead("ffmpeg")
                separator = result.command.index("|")
                self.assertEqual(
                    list(result.command[:separator]), self.tools.json(backend + ".argv.json")
                )
                self.assertEqual(list(result.command[separator + 1:]), self.tools.record_argv())

    def test_duration_ends_with_the_recorder_on_every_backend(self):
        for backend in ("ffmpeg-pulse", "parec", "pw-record"):
            with self.subTest(backend=backend):
                self.setUp()
                started = time.monotonic()
                result = self.record(self.request(backend=backend, duration_s=0.3))
                elapsed = time.monotonic() - started
                # A producer that loses its reader complains about a broken pipe; that is
                # the normal end of a timed capture, not a vanished source.
                self.assertEqual(result.stop_reason, "duration")
                self.assertEqual(result.warnings, ())
                self.assertGreaterEqual(elapsed, 0.3)
                self.assertLess(elapsed, 2.0)
                self.assertAlmostEqual(float(option(self.tools.record_argv(), "-t")), 0.3)
                self.assertEqual(self.tools.signals(), [])
                self.tools.assert_dead("ffmpeg")
                if backend != "ffmpeg-pulse":
                    self.tools.assert_dead(backend)

    def test_a_recorder_that_overruns_its_duration_is_stopped(self):
        self.patch_recorder("_DURATION_GRACE_S", 0.3)
        self.tools.set("MOCK_FFMPEG_IGNORE_DURATION", "1")
        self.tools.set("MOCK_FFMPEG_FRAMES", support.steady_frames(count=1))
        started = time.monotonic()
        result = self.record(self.request(duration_s=0.5))
        self.assertEqual(result.stop_reason, "duration")
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("delivered only 0.10 s of audio", result.warnings[0])
        self.assertEqual(self.tools.signals(), [SIGINT])
        self.tools.assert_dead("ffmpeg")

    def test_silence_stops_only_after_audio_was_heard(self):
        frames = [
            {"pts": 0, "peak": "-inf", "samples": 4800},
            {"pts": 4800, "peak": -90.0, "samples": 4800},
            {"pts": 9600, "peak": -12.0, "samples": 4800},
            {"pts": 14400, "peak": -80.5, "samples": 4800},
            {"pts": 19200, "peak": "-inf", "samples": 4800},
            {"pts": 24000, "peak": "-inf", "samples": 4800},
        ]
        self.tools.set("MOCK_FFMPEG_FRAMES", frames)
        seen = []
        started = time.monotonic()
        result = self.record(self.request(stop_after_silence_s=0.3), on_progress=seen.append)
        self.assertEqual(result.stop_reason, "silence")
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(self.master().frames, 6 * 4800)
        self.tools.assert_dead("ffmpeg")

    def test_a_quiet_gap_shorter_than_the_limit_does_not_stop(self):
        frames = [
            {"pts": 0, "peak": -12.0, "samples": 4800},
            {"pts": 4800, "peak": "-inf", "samples": 4800},
            {"pts": 9600, "peak": "-inf", "samples": 4800},
            {"pts": 14400, "peak": -30.0, "samples": 4800},
            {"pts": 19200, "peak": "-inf", "samples": 4800},
        ]
        self.tools.set("MOCK_FFMPEG_FRAMES", frames)
        result = self.record(self.request(stop_after_silence_s=0.25, duration_s=0.4))
        self.assertEqual(result.stop_reason, "duration")

    def test_silence_never_stops_a_capture_that_heard_nothing(self):
        self.tools.set("MOCK_FFMPEG_FRAMES", support.steady_frames(peak="-inf"))
        started = time.monotonic()
        result = self.record(self.request(stop_after_silence_s=0.2, duration_s=0.4))
        self.assertEqual(result.stop_reason, "duration")
        self.assertGreaterEqual(time.monotonic() - started, 0.4)

    def test_threshold_decides_what_counts_as_audio(self):
        frames = [
            {"pts": 0, "peak": -50.0, "samples": 4800},
            {"pts": 4800, "peak": -70.0, "samples": 4800},
            {"pts": 9600, "peak": -70.0, "samples": 4800},
            {"pts": 14400, "peak": -70.0, "samples": 4800},
        ]
        self.tools.set("MOCK_FFMPEG_FRAMES", frames)
        quiet_is_silence = self.record(
            self.request(stop_after_silence_s=0.25, silence_threshold_db=-60.0, duration_s=0.4)
        )
        self.assertEqual(quiet_is_silence.stop_reason, "silence")
        quiet_is_audio = self.record(
            self.request(stop_after_silence_s=0.25, silence_threshold_db=-75.0, duration_s=0.4)
        )
        self.assertEqual(quiet_is_audio.stop_reason, "duration")


class TeardownTests(RecordCase):
    def test_a_recorder_that_ignores_signals_is_killed_and_the_master_kept(self):
        self.patch_recorder("_PATIENCE_S", 0.5)
        self.tools.set("MOCK_FFMPEG_STUBBORN", "1")
        started = time.monotonic()
        result = self.record(stop=True)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(result.stop_reason, "stop-event")
        self.assertEqual(self.tools.signals(), [SIGINT, int(signal.SIGTERM)])
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("was killed", result.warnings[0])
        self.assertEqual(self.master().frames, 48000)
        self.assertEqual(self.master().data_size, 4 + 48000 * 4)
        self.tools.assert_dead("ffmpeg")

    def test_a_producer_that_ignores_sigterm_is_killed(self):
        self.tools.set("MOCK_PRODUCER_MODE", "stubborn")
        started = time.monotonic()
        result = self.record(self.request(backend="parec"), stop=True)
        self.assertLess(time.monotonic() - started, 3.5)
        self.assertEqual(result.stop_reason, "stop-event")
        self.assertEqual(result.warnings, ())
        self.assertEqual(self.tools.json("ffmpeg.input.json"), "eof")
        self.tools.assert_dead("parec")
        self.tools.assert_dead("ffmpeg")

    def test_an_exception_in_the_progress_callback_still_reaps_the_children(self):
        def explode(progress):
            # The first report can come while the recorder is still writing its frames and
            # the producer is still starting.
            if progress.elapsed_s >= 1.0:
                deadline = time.monotonic() + 5.0
                while backend == "parec" and time.monotonic() < deadline:
                    if (self.tools.state_dir / "parec.state.json").exists():
                        break
                    time.sleep(0.01)
                raise RuntimeError("progress consumer exploded")

        for backend in ("ffmpeg-pulse", "parec"):
            with self.subTest(backend=backend):
                self.setUp()
                with self.assertRaises(RuntimeError):
                    self.record(self.request(backend=backend), on_progress=explode)
                self.tools.assert_dead("ffmpeg")
                if backend == "parec":
                    self.tools.assert_dead("parec")
                # What was captured before the failure stays a complete file.
                self.assertEqual(self.master().frames, 48000)
                self.assertEqual(self.master().data_size, 4 + 48000 * 4)

    def test_a_producer_that_cannot_be_started_leaves_nothing_behind(self):
        self.tools.parec.write_text("#!/no/such/interpreter\n", encoding="utf-8")
        with self.assertRaises(MissingDependency):
            self.record(self.request(backend="parec"))
        self.assertIsNone(self.tools.record_argv())
        self.assertFalse(self.tools.master().exists())

    def test_a_master_that_cannot_be_created_is_a_capture_failure(self):
        blocker = self.tools.root / "not-a-directory"
        blocker.write_text("", encoding="utf-8")
        for backend in ("ffmpeg-pulse", "parec"):
            with self.subTest(backend=backend):
                with self.assertRaises(CaptureFailed) as caught:
                    self.record(self.request(backend=backend, master=blocker / "master.caf"))
                self.assertIn("cannot write the master", str(caught.exception))
                self.assertIsNone(self.tools.record_argv())
                self.assertIsNone(self.tools.json("parec.pid"))

    def test_a_recorder_that_cannot_be_started_reaps_the_producer(self):
        real = _recorder.subprocess.Popen
        children = []

        def popen(argv, **options):
            if not options.get("start_new_session"):
                return real(argv, **options)          # a toolchain query, not a child
            if children:
                raise PermissionError(13, "Permission denied")
            children.append(real(argv, **options))
            return children[0]

        with mock.patch.object(_recorder.subprocess, "Popen", popen):
            with self.assertRaises(CaptureFailed) as caught:
                self.record(self.request(backend="parec"))
        self.assertIn("Permission denied", str(caught.exception))
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)       # ended and reaped
        self.assertFalse(self.tools.master().exists())


class SourceAndFailureTests(RecordCase):
    def test_source_that_disappears_from_the_server_ends_the_capture(self):
        self.tools.set("MOCK_PACTL_MODE", "disappear")
        self.tools.set("MOCK_PACTL_PRESENT_CALLS", "1")
        started = time.monotonic()
        result = self.record()
        self.assertEqual(result.stop_reason, "source-gone")
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(self.master().frames, 48000)
        self.assertEqual(self.tools.signals(), [SIGINT])
        self.tools.assert_dead("ffmpeg")

    def test_recorder_whose_stream_was_ended_by_the_server_reports_source_gone(self):
        # PipeWire ends the stream of a vanished source: the recorder then finishes cleanly.
        self.tools.set("MOCK_FFMPEG_RECORD_MODE", "exit")
        self.tools.set("MOCK_PACTL_MODE", "disappear")
        self.tools.set("MOCK_PACTL_PRESENT_CALLS", "1")
        result = self.record()
        self.assertEqual(result.stop_reason, "source-gone")
        self.assertEqual(self.tools.signals(), [])
        self.assertEqual(self.master().frames, 48000)

    def test_lost_server_connection_after_audio_is_a_gone_source(self):
        self.tools.set("MOCK_FFMPEG_RECORD_MODE", "exit")
        self.tools.set("MOCK_FFMPEG_RECORD_EXIT", "1")
        self.tools.set("MOCK_FFMPEG_ERROR_LINES", ["[pulse @ 0x1] Connection terminated"])
        result = self.record()
        self.assertEqual(result.stop_reason, "source-gone")
        self.assertEqual(self.master().frames, 48000)

    def test_producer_that_lost_its_source_ends_the_capture(self):
        cases = (
            ("parec", "Stream error: Entity killed"),
            ("pw-record", "stream node 144 error: defined target not found"),
        )
        for backend, line in cases:
            with self.subTest(backend=backend):
                self.setUp()
                self.tools.set("MOCK_PRODUCER_MODE", "die")
                self.tools.set("MOCK_PRODUCER_ERROR_LINES", [line])
                started = time.monotonic()
                result = self.record(self.request(backend=backend))
                self.assertEqual(result.stop_reason, "source-gone")
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual(self.master().frames, 48000)
                self.tools.assert_dead(backend)
                self.tools.assert_dead("ffmpeg")

    def test_stream_moved_to_another_device_ends_the_capture(self):
        # PulseAudio rescues a stream whose source vanished by moving it to another one.
        self.tools.set("MOCK_PRODUCER_LINES", [
            "Connected to device afd_sink.monitor (index: 7, suspended: no).",
        ])
        self.tools.set("MOCK_PRODUCER_LATE_LINES", [
            "Stream moved to device alsa_input.mic (3, not suspended).",
        ])
        started = time.monotonic()
        result = self.record(self.request(backend="parec"))
        self.assertEqual(result.stop_reason, "source-gone")
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(result.warnings, ())
        self.tools.assert_dead("parec")
        self.tools.assert_dead("ffmpeg")

    def test_capture_connected_to_another_device_from_the_start_fails(self):
        self.tools.set("MOCK_FFMPEG_FRAMES", [])
        self.tools.set("MOCK_PRODUCER_LINES", [
            "Connected to device alsa_input.mic (index: 3, suspended: no).",
        ])
        with self.assertRaises(CaptureFailed) as caught:
            self.record(self.request(backend="parec"))
        self.assertIn("another device than afd_sink.monitor", str(caught.exception))
        self.tools.assert_dead("parec")
        self.tools.assert_dead("ffmpeg")
        self.assertFalse(self.tools.master().exists())

    def test_recorder_that_dies_on_startup_reports_its_own_words(self):
        self.tools.set("MOCK_FFMPEG_RECORD_MODE", "die")
        self.tools.set("MOCK_FFMPEG_ERROR_LINES", [
            "[in#0 @ 0x1] Unknown input format: 'pulse'",
            "Error opening input file afd_sink.monitor.",
        ])
        started = time.monotonic()
        with self.assertRaises(CaptureFailed) as caught:
            self.record()
        self.assertLess(time.monotonic() - started, 2.0)
        message = str(caught.exception)
        self.assertIn("ffmpeg-pulse recorder failed", message)
        self.assertIn("Unknown input format: 'pulse'", message)
        self.assertIn("Error opening input file", message)
        self.tools.assert_dead("ffmpeg")
        # A master that never received audio is not left lying around.
        self.assertFalse(self.tools.master().exists())

    def test_server_refusing_the_connection_at_start_is_a_failure_not_a_gone_source(self):
        self.tools.set("MOCK_FFMPEG_RECORD_MODE", "die")
        self.tools.set("MOCK_FFMPEG_ERROR_LINES", ["[pulse @ 0x1] Connection failure: Connection refused"])
        with self.assertRaises(CaptureFailed) as caught:
            self.record()
        self.assertIn("Connection refused", str(caught.exception))

    def test_recorder_that_dies_while_recording_fails_but_keeps_the_audio(self):
        self.tools.set("MOCK_FFMPEG_RECORD_MODE", "exit")
        self.tools.set("MOCK_FFMPEG_RECORD_EXIT", "228")
        self.tools.set("MOCK_FFMPEG_ERROR_LINES", ["[out#0] Error writing: No space left on device"])
        with self.assertRaises(CaptureFailed) as caught:
            self.record()
        self.assertIn("No space left on device", str(caught.exception))
        self.assertEqual(self.master().frames, 48000)
        self.assertEqual(self.master().data_size, 4 + 48000 * 4)

    def test_producer_failure_with_the_source_still_there_is_a_capture_failure(self):
        self.tools.set("MOCK_PRODUCER_MODE", "die")
        self.tools.set("MOCK_PRODUCER_ERROR_LINES", ["pa_stream_connect_record() failed: Invalid argument"])
        with self.assertRaises(CaptureFailed) as caught:
            self.record(self.request(channels=SURROUND_7_1, backend="parec"))
        message = str(caught.exception)
        self.assertIn("parec recorder failed", message)
        self.assertIn("Invalid argument", message)
        self.tools.assert_dead("parec")
        self.tools.assert_dead("ffmpeg")


class ReportingTests(RecordCase):
    def test_progress_starts_with_the_first_audio_then_comes_once_a_second(self):
        seen = []

        def note(progress):
            seen.append((time.time(), progress))

        self.tools.set("MOCK_FFMPEG_FRAMES", support.steady_frames(count=14))
        result = self.record(self.request(duration_s=1.4), on_progress=note)
        self.assertEqual(result.stop_reason, "duration")
        self.assertEqual(len(seen), 2)
        launched = (self.tools.state_dir / "ffmpeg.pid").stat().st_mtime
        self.assertLess(seen[0][0] - launched, 0.5)
        self.assertGreater(seen[1][0] - seen[0][0], 0.99)
        # The first call may come while the recorder is still delivering its first frames.
        self.assertGreater(seen[0][1].elapsed_s, 0.0)
        self.assertEqual(seen[1][1].elapsed_s, 1.4)
        for _, progress in seen:
            self.assertTrue(progress.heard_audio)
            self.assertEqual(progress.silent_for_s, 0.0)

    def test_progress_reports_how_long_it_has_been_silent(self):
        self.tools.set("MOCK_FFMPEG_FRAMES", [
            {"pts": 0, "peak": -12.0, "samples": 4800},
            {"pts": 4800, "peak": "-inf", "samples": 4800},
            {"pts": 9600, "peak": "-inf", "samples": 2400},
        ])
        seen = []
        self.patch_recorder("_PROGRESS_S", 0.1)
        self.record(self.request(duration_s=0.25), on_progress=seen.append)
        last = seen[-1]
        self.assertAlmostEqual(last.elapsed_s, 0.25)
        self.assertTrue(last.heard_audio)
        self.assertAlmostEqual(last.silent_for_s, 0.15)

    def test_log_holds_the_command_and_what_the_tools_said_but_no_meter_noise(self):
        log_path = self.tools.root / "logs" / "record.log"
        self.tools.set("MOCK_FFMPEG_EXTRA_LINES", ["[pulse @ 0x1] something informational"])
        self.tools.set("MOCK_PRODUCER_LINES", [
            "Connected to device afd_sink.monitor (index: 7, suspended: no).",
            "Time: 0.053 sec; Latency: 13348 usec.",
            "Stream overrun.",
        ])
        result = self.record(self.request(backend="parec", log_path=log_path), stop=True)
        text = log_path.read_text(encoding="utf-8")
        self.assertIn("--device=afd_sink.monitor", text.splitlines()[0])
        self.assertIn("[pulse @ 0x1] something informational", text)
        self.assertIn("Connected to device afd_sink.monitor", text)
        self.assertNotIn("Time: 0.053", text)
        self.assertNotIn("lavfi.astats", text)
        self.assertEqual(result.warnings, ("Stream overrun.",))

    def test_warnings_name_overruns_discontinuities_and_full_scale(self):
        self.tools.set("MOCK_FFMPEG_EXTRA_LINES", ["[pulse @ 0x1] buffer overrun, samples dropped"])
        self.tools.set("MOCK_FFMPEG_FRAMES", [
            {"pts": 0, "peak": -20.0, "samples": 4800},
            {"pts": 9600, "peak": 0.0, "samples": 4800},
        ])
        result = self.record(self.request(duration_s=0.2))
        self.assertEqual(len(result.warnings), 3)
        self.assertIn("[pulse @ 0x1] buffer overrun, samples dropped", result.warnings)
        self.assertIn("timestamp discontinuity: expected sample 4800, got 9600", result.warnings)
        self.assertTrue(any("reaches full scale" in warning for warning in result.warnings))

    def test_float_capture_above_full_scale_is_reported_with_its_level(self):
        self.tools.set("MOCK_FFMPEG_FRAMES", [{"pts": 0, "peak": 2.5, "samples": 9600}])
        result = self.record(self.request(format="float32le", duration_s=0.2))
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("exceeds full scale by 2.50 dB", result.warnings[0])
        exactly_full_scale = [{"pts": 0, "peak": 0.0, "samples": 9600}]
        self.tools.set("MOCK_FFMPEG_FRAMES", exactly_full_scale)
        self.assertEqual(self.record(self.request(format="float32le", duration_s=0.2)).warnings, ())

    def test_capture_that_falls_behind_the_clock_for_good_is_reported(self):
        self.patch_recorder("_STALL_WINDOW", 10)
        frames = [{"pts": index * 480, "peak": -20.0, "samples": 480, "wait": 0.01}
                  for index in range(45)]
        frames[20]["wait"] = 0.6          # audio stops arriving, then resumes without catching up
        self.tools.set("MOCK_FFMPEG_FRAMES", frames)
        result = self.record(self.request(duration_s=0.45))
        self.assertEqual(len(result.warnings), 1)
        self.assertRegex(result.warnings[0], r"fell 0\.[56]\d s behind real time around 0\.3 s")

    def test_late_audio_that_catches_up_is_not_reported(self):
        self.patch_recorder("_STALL_WINDOW", 10)
        frames = [{"pts": index * 480, "peak": -20.0, "samples": 480, "wait": 0.01}
                  for index in range(60)]
        frames[20]["wait"] = 0.3
        for index in range(21, 50):
            frames[index]["wait"] = 0     # the delayed audio arrives in a burst
        self.tools.set("MOCK_FFMPEG_FRAMES", frames)
        self.assertEqual(self.record(self.request(duration_s=0.6)).warnings, ())

    def test_capture_without_audio_is_reported_and_leaves_an_empty_master(self):
        self.tools.set("MOCK_FFMPEG_FRAMES", [])
        result = self.record(stop=True)
        self.assertEqual(result.stop_reason, "stop-event")
        self.assertEqual(result.duration_s, 0.0)
        self.assertEqual(result.warnings, ("no audio was captured",))
        self.assertEqual(self.master().frames, 0)
        self.assertEqual(self.master().data_size, 4)

    def test_duration_is_what_the_master_holds(self):
        self.tools.set("MOCK_FFMPEG_FRAMES", [{"pts": 0, "peak": -20.0, "samples": 1234}])
        self.tools.set("MOCK_FFMPEG_PARTIAL_FRAME_BYTES", "3")
        result = self.record(self.request(format="s24le", channels=SURROUND_5_1), stop=True)
        self.assertEqual(self.master().frames, 1234)
        self.assertEqual(len(self.master().samples), 1234 * 18)
        self.assertAlmostEqual(result.duration_s, 1234 / 48000.0)


class FormatTests(RecordCase):
    def test_master_is_written_behind_the_header_in_the_captured_format(self):
        cases = (
            ("s16le", 16, 2, "pcm_s16le"),
            ("s24le", 24, 2, "pcm_s24le"),
            ("s32le", 32, 2, "pcm_s32le"),
            ("float32le", 32, 3, "pcm_f32le"),
            ("u8", 8, 2, "pcm_s8"),
        )
        for name, bits, flags, codec in cases:
            with self.subTest(format=name):
                self.setUp()
                request = self.request(format=name, channels=SURROUND_5_1_SIDE, rate=44100,
                                       backend="parec")
                self.tools.master().write_bytes(b"left over from an earlier capture" * 1000)
                result = self.record(request, stop=True)
                master = self.master()
                self.assertEqual(result.spec, request.spec)
                self.assertEqual((master.rate, master.bits, master.flags), (44100.0, bits, flags))
                self.assertEqual(master.channels(), SURROUND_5_1_SIDE)
                self.assertEqual(master.frames, 48000)
                self.assertEqual(master.samples[:master.bytes_per_frame], b"\x01" * master.bytes_per_frame)
                argv = self.tools.record_argv()
                self.assertEqual(option(argv[argv.index("-filter_complex"):], "-c:a"), codec)
                self.assertEqual(long_option(self.tools.json("parec.argv.json"), "--format"), name)

    def test_padded_24_bit_is_captured_as_32_bit_at_its_true_level(self):
        request = self.request(format="s24-32le", backend="parec")
        result = self.record(request, stop=True)
        self.assertEqual(result.spec, SampleSpec("s32le", 48000, 2))
        self.assertEqual(long_option(self.tools.json("parec.argv.json"), "--format"), "s32le")
        self.assertEqual(option(self.tools.record_argv(), "-f"), "s32le")
        self.assertEqual(self.master().bits, 32)

    def test_channels_are_requested_and_stored_in_native_order(self):
        alsa_order = ("FL", "FR", "BL", "BR", "FC", "LFE")
        result = self.record(self.request(channels=alsa_order, backend="parec"), stop=True)
        self.assertEqual(result.channels, SURROUND_5_1)
        self.assertEqual(
            long_option(self.tools.json("parec.argv.json"), "--channel-map"),
            "front-left,front-right,front-center,lfe,rear-left,rear-right",
        )
        master = self.master()
        self.assertEqual(master.layout_tag, 0x10000)
        self.assertEqual(master.channels(), SURROUND_5_1)

    def test_auto_judges_the_pulse_device_by_the_native_order(self):
        alsa_order = ("FL", "FR", "BL", "BR", "FC", "LFE")
        result = self.record(self.request(channels=alsa_order), stop=True)
        self.assertEqual(result.backend, "ffmpeg-pulse")
        self.assertEqual(result.channels, SURROUND_5_1)
        self.assertEqual(self.master().channels(), SURROUND_5_1)

    def test_children_inherit_the_stream_properties(self):
        self.tools.set("PULSE_PROP", "media.role=production")
        self.record(self.request(backend="parec"), stop=True)
        for name in ("parec", "ffmpeg"):
            properties = self.tools.json(name + ".env.json")["PULSE_PROP"].split()
            self.assertEqual(properties[0], "media.role=production")
            self.assertIn("node.dont-reconnect=true", properties)


class ValidationTests(RecordCase):
    def test_invalid_requests_fail_before_any_process_starts(self):
        mismatch = CaptureRequest(
            source="afd_sink.monitor",
            spec=SampleSpec(format="s16le", rate=48000, channels=3),
            channels=("FL", "FR"),
            master_path=self.tools.master(),
        )
        cases = (
            ("unknown sample format", self.request(format="s24be")),
            ("zero rate", self.request(rate=0)),
            ("channel count mismatch", mismatch),
            ("duplicate channels", self.request(channels=("FL", "FL"))),
            ("unknown channel", self.request(channels=("FL", "AUX0"))),
            ("empty source", self.request(source="")),
            ("zero duration", self.request(duration_s=0.0)),
            ("negative silence window", self.request(stop_after_silence_s=-0.5)),
            ("unknown backend", self.request(backend="alsa")),
        )
        for label, request in cases:
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    self.record(request, stop=True)
        self.assertIsNone(self.tools.record_argv())
        self.assertFalse(self.tools.master().exists())

    def test_missing_source_is_reported_before_the_recorder_starts(self):
        self.tools.set("MOCK_PACTL_MODE", "absent")
        with self.assertRaises(CaptureFailed) as caught:
            self.record(stop=True)
        self.assertIn("capture source does not exist: afd_sink.monitor", str(caught.exception))
        self.assertIsNone(self.tools.record_argv())
        self.assertFalse(self.tools.master().exists())

    def test_a_source_alias_is_not_looked_up_by_name(self):
        self.tools.set("MOCK_PACTL_MODE", "absent")
        result = self.record(self.request(source="@DEFAULT_MONITOR@"), stop=True)
        self.assertEqual(result.stop_reason, "stop-event")
        self.assertEqual(option(self.tools.record_argv(), "-i"), "@DEFAULT_MONITOR@")

    def test_unreachable_server_does_not_block_a_capture_that_works(self):
        self.tools.set("MOCK_PACTL_MODE", "error")
        result = self.record(stop=True)
        self.assertEqual(result.stop_reason, "stop-event")
        self.assertEqual(self.master().frames, 48000)

    def test_forced_unfaithful_backend_is_refused_before_spawning(self):
        with self.assertRaises(CaptureFailed) as caught:
            self.record(self.request(channels=SURROUND_5_1_SIDE, backend="ffmpeg-pulse"), stop=True)
        self.assertIn("side-left,side-right", str(caught.exception))
        self.assertIsNone(self.tools.record_argv())
        self.assertFalse(self.tools.master().exists())

    def test_missing_tools_are_missing_dependencies(self):
        self.tools.set("AFD_PAREC", str(self.tools.root / "missing-parec"))
        self.tools.set("AFD_PW_RECORD", str(self.tools.root / "missing-pw-record"))
        with self.assertRaises(MissingDependency) as caught:
            self.record(self.request(channels=SURROUND_5_1_SIDE), stop=True)
        self.assertIn("5.1(side)", str(caught.exception))
        with self.assertRaises(MissingDependency) as caught:
            self.record(self.request(backend="parec"), stop=True)
        self.assertIn("capture backend is not installed: parec", str(caught.exception))
        self.tools.set("AFD_FFMPEG", str(self.tools.root / "no-such" / "ffmpeg"))
        with self.assertRaises(MissingDependency) as caught:
            self.record(stop=True)
        self.assertIn("ffmpeg is not installed", str(caught.exception))
        self.assertIsNone(self.tools.record_argv())
        self.assertFalse(self.tools.master().exists())


if __name__ == "__main__":
    unittest.main()
