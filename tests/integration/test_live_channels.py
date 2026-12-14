"""G2: one tone per channel comes back on that channel only, crosstalk below -60 dB.

Three ways into the recorder are covered for stereo, 5.1 and 7.1: the monitor of an existing
sink (``--sink``), a capture sink shaped like the stream (``--app``), and the wide capture
sink of ``afd run``, where the channels the program lacks are dropped afterwards.
"""
from __future__ import annotations

import shlex
from pathlib import Path
from typing import Optional

from .support import (RATE, TONES, Audio, LiveCase, capture_args, live_only, player_command,
                      program_source)


@live_only
class MonitorChannelTests(LiveCase):
    def capture(self, layout: str) -> Audio:
        self.load_speakers(layout)
        output = self.artifacts / "monitor.flac"
        running = self.cli_background(capture_args(
            "record", ["--sink", self.speakers], output, "--stop-after-silence", "0.7"))
        self.wait_recording(self.speakers + ".monitor", running)
        self.start_player(layout, lead=1.0, program=2.0, tail=2.0)
        self.finish(running)
        audio, _probe, _manifest = self.assert_capture(output, layout, "monitor")
        return audio

    def test_stereo(self) -> None:
        self.assert_channel_isolation(self.capture("stereo"), "stereo")

    def test_5_1(self) -> None:
        self.assert_channel_isolation(self.capture("5.1"), "5.1")

    def test_5_1_side(self) -> None:
        self.assert_channel_isolation(self.capture("5.1(side)"), "5.1(side)")

    def test_7_1(self) -> None:
        self.assert_channel_isolation(self.capture("7.1"), "7.1")


@live_only
class AppChannelTests(LiveCase):
    def capture(self, layout: str) -> Audio:
        self.load_speakers(layout)
        output = self.artifacts / "app.flac"
        running = self.cli_background(capture_args(
            "record", ["--app", self.base, "--wait", "20"], output,
            "--no-listen", "--stop-after-silence", "0.7"))
        # afd is waiting for this stream: it shapes its sink like it and takes it over.
        self.start_player(layout, lead=3.0, program=2.0, tail=4.0)
        self.wait_recording(self.capture_sink + ".monitor", running)
        self.finish(running)
        self.assertEqual(self.stream_sink(self.base), self.speakers,
                         "the isolated stream was not put back on its sink")
        audio, _probe, manifest = self.assert_capture(output, layout, "isolate")
        self.assertEqual(manifest["source"]["layout"], layout,
                         "the capture sink was not shaped like the stream")
        return audio

    def test_stereo(self) -> None:
        self.assert_channel_isolation(self.capture("stereo"), "stereo")

    def test_5_1(self) -> None:
        self.assert_channel_isolation(self.capture("5.1"), "5.1")

    def test_5_1_side(self) -> None:
        self.assert_channel_isolation(self.capture("5.1(side)"), "5.1(side)")

    def test_7_1(self) -> None:
        self.assert_channel_isolation(self.capture("7.1"), "7.1")


@live_only
class RunChannelTests(LiveCase):
    def capture(self, layout: str, kept: Optional[str]) -> Audio:
        self.load_speakers("stereo")
        output = self.artifacts / "run.flac"
        player = player_command(program_source(layout, 1.5, 2.0, 0.5), layout, self.base, None)
        # The player names no device, so it plays where PULSE_SINK points. Refuse to play at
        # all unless that is afd's capture sink: anything else could be somebody's speakers.
        guarded = 'test "$PULSE_SINK" = %s || exit 97; exec %s' % (
            shlex.quote(self.capture_sink), shlex.join(player))
        finished = self.cli_ok(
            ["run", "--rate", str(RATE), "--no-listen", "--codec", "flac", "-o", str(output),
             "--json", "--", "sh", "-c", guarded])
        summary = self.summary(finished)
        self.assertEqual(summary["command_exit_status"], 0, "the player failed: %s" % finished.stderr)
        self.assertEqual(summary["source"]["mode"], "exec")
        self.assertEqual(summary["capture"]["layout"], "7.1",
                         "without --layout the capture sink of `run` is 7.1")
        self.assertEqual(summary["select"], kept)
        audio, _probe, _manifest = self.assert_capture(output, layout, "exec")
        return audio

    def test_stereo(self) -> None:
        self.assert_channel_isolation(self.capture("stereo", "stereo"), "stereo")

    def test_5_1(self) -> None:
        self.assert_channel_isolation(self.capture("5.1", "5.1"), "5.1")

    def test_5_1_side(self) -> None:
        self.assert_channel_isolation(self.capture("5.1(side)", "5.1(side)"), "5.1(side)")

    def test_7_1_fills_the_sink_and_drops_nothing(self) -> None:
        self.assert_channel_isolation(self.capture("7.1", None), "7.1")

    def test_mono_program_comes_back_on_both_front_channels(self) -> None:
        self.load_speakers("stereo")
        output = self.artifacts / "mono.flac"
        player = player_command(program_source("mono", 1.5, 2.0, 0.5), "mono", self.base, None)
        guarded = 'test "$PULSE_SINK" = %s || exit 97; exec %s' % (
            shlex.quote(self.capture_sink), shlex.join(player))
        summary = self.summary(self.cli_ok(
            ["run", "--rate", str(RATE), "--no-listen", "--codec", "flac", "-o", str(output),
             "--json", "--", "sh", "-c", guarded]))

        # The server plays a mono stream on FL and FR of the wide sink, so those two are the
        # program's channels; keeping "mono" (FC) would keep the one channel that is silent.
        self.assertEqual(summary["select"], "stereo")
        self.assertTrue(any("mono" in warning for warning in summary["warnings"]),
                        "nothing told the user why a mono program became two channels")
        audio, _probe, manifest = self.assert_capture(output, "stereo", "exec")
        left, right = self.tone_levels(audio, TONES["mono"][0])
        self.assertGreater(left, 0.05)
        self.assertAlmostEqual(left, right, delta=left * 0.001)
        self.assertEqual(manifest["output"]["select"]["applied"], True)
