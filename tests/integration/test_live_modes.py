"""G6 and the background pair: a stereo program stays stereo in every mode.

``--app`` shapes the capture sink like the stream. ``afd run`` and ``--system`` create a 7.1
sink before they know the program and drop the channels it does not have, so the file is
stereo there too: no centre, LFE or rear channel is invented on the way. ``--system`` is in
``test_live_server``, next to the default-sink assertions it needs.
"""
from __future__ import annotations

import shlex
import shutil
import subprocess

from .support import (FFMPEG, RATE, LiveCase, capture_args, live_only, player_command,
                      program_source)


@live_only
class StereoProgramTests(LiveCase):
    def test_app_capture_is_stereo(self) -> None:
        self.load_speakers("stereo")
        output = self.artifacts / "app.flac"
        running = self.cli_background(capture_args(
            "record", ["--app", self.base, "--wait", "20"], output,
            "--no-listen", "--stop-after-silence", "0.7"))
        self.start_player("stereo", lead=3.0, program=2.0, tail=4.0, amplitude=0.2)
        self.wait_recording(self.capture_sink + ".monitor", running)
        summary = self.summary(self.finish(running))

        self.assertIsNone(summary["select"], "a sink shaped like the stream has nothing to drop")
        audio, _probe, _manifest = self.assert_capture(output, "stereo", "isolate")
        self.assert_channel_isolation(audio, "stereo")

    def test_run_capture_is_stereo(self) -> None:
        self.load_speakers("stereo")
        before = self.server_state()
        output = self.artifacts / "run.flac"
        player = player_command(program_source("stereo", 1.5, 2.0, 0.5, amplitude=0.2),
                                "stereo", self.base, None)
        guarded = 'test "$PULSE_SINK" = %s || exit 97; exec %s' % (
            shlex.quote(self.capture_sink), shlex.join(player))
        finished = self.cli_ok(
            ["run", "--rate", str(RATE), "--no-listen", "--codec", "flac", "-o", str(output),
             "--json", "--", "sh", "-c", guarded])
        summary = self.summary(finished)

        self.assertEqual(summary["command_exit_status"], 0)
        self.assertEqual(summary["select"], "stereo")
        audio, _probe, manifest = self.assert_capture(output, "stereo", "exec")
        self.assert_channel_isolation(audio, "stereo")
        self.assertEqual([stream["channels"] for stream in manifest["source"]["streams"]], [["FL", "FR"]])
        self.assert_state_restored(before)

    def test_run_captures_a_program_that_talks_to_pipewire_directly(self) -> None:
        if shutil.which("pw-cat") is None:
            self.skipTest("needs pw-cat, a player that does not use the PulseAudio protocol")
        usage = subprocess.run(["pw-cat", "--help"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if b"--raw" not in usage.stdout:
            self.skipTest("this pw-cat cannot play raw samples from a pipe")
        self.load_speakers("stereo")
        before = self.server_state()
        output = self.artifacts / "native.flac"
        render = [FFMPEG, "-nostdin", "-v", "error", "-re", "-f", "lavfi",
                  "-i", program_source("stereo", 1.5, 2.0, 0.5, amplitude=0.2),
                  "-ar", str(RATE), "-ac", "2", "-f", "s16le", "-"]
        play = ["pw-cat", "--playback", "--raw", "--format", "s16", "--rate", str(RATE),
                "--channels", "2", "--channel-map", "FL,FR", "-"]
        # Such a program ignores PULSE_SINK; without PIPEWIRE_NODE it would play to the
        # default sink and the capture would be silent.
        guarded = 'test "$PIPEWIRE_NODE" = %s || exit 97; %s | %s' % (
            shlex.quote(self.capture_sink), shlex.join(render), shlex.join(play))
        finished = self.cli_ok(
            ["run", "--no-listen", "--codec", "flac", "-o", str(output), "--json", "--", "sh", "-c", guarded])
        summary = self.summary(finished)

        self.assertEqual(summary["command_exit_status"], 0)
        self.assertEqual(summary["select"], "stereo")
        audio, _probe, _manifest = self.assert_capture(output, "stereo", "exec")
        self.assert_channel_isolation(audio, "stereo")
        self.assert_state_restored(before)

    def test_start_then_stop_writes_the_capture(self) -> None:
        self.load_speakers("stereo")
        before = self.server_state()
        output = self.artifacts / "background.flac"

        started = self.cli_ok(capture_args(
            "start", ["--app", self.base, "--wait", "30"], output, "--no-listen"), timeout=40)
        self.assertEqual(self.summary(started)["state"], "active")
        self.assertEqual(self.status()["state"], "active")

        player = self.start_player("stereo", lead=3.0, program=2.0, tail=1.0, amplitude=0.2)
        self.wait_for(lambda: self.stream_sink(self.base) == self.capture_sink, 30,
                      "the worker to take the stream over")
        self.wait_player(player)

        stopped = self.cli_ok(["stop"], timeout=120)
        self.assertEqual(stopped.stdout.strip(), str(output), "stop must print the finished file")
        self.assertEqual(self.status()["state"], "inactive")
        audio, _probe, _manifest = self.assert_capture(output, "stereo", "isolate")
        self.assert_channel_isolation(audio, "stereo")
        self.assert_state_restored(before)

    def test_start_reports_a_target_that_does_not_exist(self) -> None:
        self.load_speakers("stereo")
        before = self.server_state()
        finished = self.cli(["start", "--sink", self.base + "_no_such_sink"], timeout=40)

        self.assertEqual(finished.returncode, 6, finished.stderr)
        self.assertEqual(finished.stdout, "")
        self.assertEqual(self.status()["state"], "inactive")
        self.assert_state_restored(before)

    def test_listen_keeps_the_program_audible_on_the_default_output(self) -> None:
        self.load_speakers("stereo")
        player = self.start_player("stereo", lead=5.0, program=2.0, tail=5.0, amplitude=0.2)
        before = self.server_state()
        output = self.artifacts / "listen.flac"

        running = self.cli_background(capture_args(
            "record", ["--app", self.base], output, "--stop-after-silence", "0.7"))
        attached = self.wait_recording(self.capture_sink + ".monitor", running)
        # The program left its sink for the capture sink; afd must play it on the default
        # output meanwhile, or the user hears nothing.
        self.assertEqual(self.stream_sink(self.base), self.capture_sink)
        self.assertTrue(self.other_streams_on(self.default_out, self.base),
                        "nothing plays on the default output while the program is captured")
        self.assert_recording_before_program(player, attached)
        self.finish(running)

        self.assert_capture(output, "stereo", "isolate")
        self.assert_state_restored(before)
