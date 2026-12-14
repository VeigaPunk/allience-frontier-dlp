"""G5: after a capture the audio server is as it was, also after a killed worker.

The state compared is the loaded modules, the sinks, the default sink and the sink of every
playback stream, taken while the test's player is already running.
"""
from __future__ import annotations

import os
import signal
import time
from pathlib import Path

from afd.contracts import Exit

from .support import RATE, LiveCase, _pid_alive, capture_args, live_only


@live_only
class ServerStateTests(LiveCase):
    def test_app_capture_puts_the_stream_back(self) -> None:
        self.load_speakers("stereo")
        player = self.start_player("stereo", lead=5.0, program=2.0, tail=5.0, amplitude=0.2)
        before = self.server_state()
        output = self.artifacts / "app.flac"

        running = self.cli_background(capture_args(
            "record", ["--app", self.base], output, "--no-listen", "--stop-after-silence", "0.7"))
        attached = self.wait_recording(self.capture_sink + ".monitor", running)
        self.assertEqual(self.stream_sink(self.base), self.capture_sink)
        self.assert_recording_before_program(player, attached)
        summary = self.summary(self.finish(running))

        self.assertEqual(summary["restore"]["streams_restored"], 1)
        self.assertEqual(summary["restore"]["warnings"], [])
        self.assert_capture(output, "stereo", "isolate")
        self.assertIsNone(player.process.poll(), "the player did not survive the capture")
        self.assert_state_restored(before)

    def test_monitor_capture_changes_nothing(self) -> None:
        self.load_speakers("stereo")
        player = self.start_player("stereo", lead=5.0, program=2.0, tail=5.0, amplitude=0.2)
        before = self.server_state()
        output = self.artifacts / "monitor.flac"

        running = self.cli_background(capture_args(
            "record", ["--sink", self.speakers], output, "--stop-after-silence", "0.7"))
        attached = self.wait_recording(self.speakers + ".monitor", running)
        self.assert_state_restored(before, timeout=0.0)   # a monitor capture changes nothing at all
        self.assert_recording_before_program(player, attached)
        self.finish(running)

        self.assert_capture(output, "stereo", "monitor")
        self.assert_state_restored(before)

    def test_system_capture_takes_the_default_sink_and_gives_it_back(self) -> None:
        self.load_speakers("stereo")
        player = self.start_player("stereo", lead=6.0, program=2.0, tail=5.0, amplitude=0.2)
        before = self.server_state()
        self.assertEqual(before.default_sink, self.default_out)
        output = self.artifacts / "system.flac"

        running = self.cli_background(capture_args(
            "record", ["--system", "--rate", str(RATE)], output,
            "--no-listen", "--stop-after-silence", "0.7"))
        attached = self.wait_recording(self.capture_sink + ".monitor", running)
        self.assertEqual(self.default_sink(), self.capture_sink)
        self.assertEqual(self.stream_sink(self.base), self.capture_sink)
        self.assert_recording_before_program(player, attached)
        summary = self.summary(self.finish(running))

        # G6: the sink is 7.1 because the program was unknown; the file is the stereo program.
        self.assertEqual(summary["capture"]["layout"], "7.1")
        self.assertEqual(summary["select"], "stereo")
        self.assertTrue(summary["restore"]["default_sink_restored"])
        audio, _probe, _manifest = self.assert_capture(output, "stereo", "system")
        self.assert_channel_isolation(audio, "stereo")
        self.assertEqual(self.stream_sink(self.base), self.speakers)
        self.assert_state_restored(before)

    def test_streams_that_start_while_afd_waits_go_back_to_their_own_sink(self) -> None:
        """G5 for the hotkey case: afd is started first and the program afterwards.

        A stream is taken over within milliseconds of its creation then, at a moment when the
        server may not have placed it on a sink yet. Wherever afd first saw it, it has to go
        back to the sink its program chose, which here is not the default sink. The window is
        narrow, so several programs are started one after another.
        """
        self.load_speakers("stereo")
        misplaced = []
        for round_number in range(12):
            output = self.artifacts / ("waited-%02d.flac" % round_number)
            running = self.cli_background(capture_args(
                "record", ["--app", self.base, "--wait", "20"], output,
                "--no-listen", "--duration", "0.6"))
            time.sleep(0.3)
            player = self.start_player("stereo", lead=0.0, program=30.0, tail=0.0, amplitude=0.2)
            summary = self.summary(self.finish(running, timeout=60))
            self.wait_for(lambda: self.stream_sink(self.base) != self.capture_sink, 10,
                          "the stream to leave the capture sink")
            time.sleep(0.3)
            where = self.stream_sink(self.base)
            if where != self.speakers:
                misplaced.append("round %d: on %s; restore reported %s" % (
                    round_number, where, summary["restore"]))
            self._terminate(player.process)
            self.wait_stream_gone(self.base)
        self.assertEqual(misplaced, [], "streams were not put back on %s" % self.speakers)

    def test_stop_repairs_after_a_killed_worker(self) -> None:
        self.load_speakers("stereo")
        before = self.server_state()
        output = self.artifacts / "killed.flac"

        self.cli_ok(capture_args(
            "start", ["--app", self.base, "--wait", "30"], output, "--no-listen"), timeout=40)
        player = self.start_player("stereo", lead=2.0, program=3.0, tail=20.0, amplitude=0.2)
        self.wait_for(lambda: self.stream_sink(self.base) == self.capture_sink, 30,
                      "the worker to take the stream over")
        self.wait_for(lambda: self.recorder_attached(self.capture_sink + ".monitor"), 30,
                      "the worker's recorder")
        worker = int(self.wait_status("active")["pid"])
        # Let two seconds of the program reach the master before the worker dies.
        time.sleep(max(0.0, player.started + player.lead + 2.0 - time.monotonic()))

        os.kill(worker, signal.SIGKILL)
        self.wait_for(lambda: not _pid_alive(worker), 15, "the worker to die")
        self.assertEqual(self.status()["state"], "stale")
        self.assertEqual(self.stream_sink(self.base), self.capture_sink,
                         "nothing was left to repair")

        stopped = self.cli(["stop"], timeout=120)
        self.assertEqual(stopped.returncode, int(Exit.OK), stopped.stderr)
        self.assertEqual(stopped.stdout.strip(), "repaired")
        self.assertEqual(self.status()["state"], "inactive")
        self.assertEqual(self.stream_sink(self.base), self.speakers,
                         "the stream was not put back on its sink")
        self.assertIsNone(player.process.poll(), "the repair disturbed the player")

        # What was recorded until the kill is still there and can be finished by hand.
        masters = sorted(self.artifacts.glob("afd-master-*.caf"))
        self.assertEqual(len(masters), 1, "the killed capture left no master")
        self.assertIn(str(masters[0]), stopped.stderr, "stop did not say where the capture is")
        recovered = self.artifacts / "recovered.flac"
        self.cli_ok(["trim", masters[0], "--codec", "flac", "-o", recovered])
        self.assert_capture_file_is_stereo(recovered)

        self._terminate(player.process)
        self.wait_stream_gone(self.base)
        self.assert_state_restored(before)

    def assert_capture_file_is_stereo(self, path: Path) -> None:
        probe = self.probe_audio(path)
        self.assertEqual((probe["channels"], probe["layout"], probe["rate"]), (2, "stereo", RATE))
        self.assertGreater(self.decode_audio(path, 2).frames, RATE, "less than a second was recovered")
